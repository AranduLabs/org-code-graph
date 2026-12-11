"""Call extraction (tree-sitter), query-time resolution (trace_calls), MCP text rendering, CLI `calls`."""

import json

import anyio
import pytest
from typer.testing import CliRunner

from org_code_graph.app import index_outdated_message, open_app
from org_code_graph.cli.main import app as cli
from org_code_graph.config import load_config
from org_code_graph.db import queries
from org_code_graph.mcp.render import render
from org_code_graph.mcp.server import OrgCodeGraphTools, build_server, dumps
from org_code_graph.parsing import calls
from org_code_graph.parsing.ctags import parse_file
from org_code_graph.sync.indexer import INDEX_VERSION, BlobInput, build_records
from tests.fixtures.gitrepo import TempRepo

runner = CliRunner()


def _calls(path: str, src: str) -> dict[str, list[str]]:
    pf = parse_file(path, src.encode())
    out = calls.extract_calls(src.encode(), pf.language, pf.symbols, path)
    assert out is not None, f"no call data for {path}"
    return {s.qualified_name: c for s, c in zip(pf.symbols, out)}


# -- extraction per language ------------------------------------------------------------------
def test_python_calls_innermost_symbol_and_method_calls():
    src = (
        "import os\n\n"
        "def outer(x):\n"
        "    y = os.path.join(x)\n"
        "    def inner(z):\n"
        "        return obj.deep.h(z)\n"
        "    return inner(y)\n\n"
        "class Svc:\n"
        "    def run(self):\n"
        "        return self.go(helper(Foo()))\n\n"
        "    def go(self, v):\n"
        "        return self.go(v)\n"
    )
    got = _calls("m.py", src)
    # a closure's calls count for the closure and its enclosing function; not for an enclosing class
    assert got["outer"] == ["h", "inner", "join"]
    assert got["outer.inner"] == ["h"]
    assert got["Svc.run"] == ["Foo", "go", "helper"]
    assert got["Svc.go"] == ["go"]  # recursion is kept
    assert got["Svc"] == []


def test_typescript_and_javascript_calls():
    ts = (
        "export function helper(x: number) { return Math.max(x, 1); }\n"
        "export class Svc {\n"
        "  run(): number {\n"
        "    const m = new Map<string, number>();\n"
        "    return this.go(helper(1));\n"
        "  }\n"
        "  go(v: number) { return obj?.deep.call(v); }\n"
        "}\n"
        "export const arrow = (a) => { return helper(a); };\n"
    )
    got = _calls("a.ts", ts)
    assert got["helper"] == ["max"]
    assert got["Svc.run"] == ["Map", "go", "helper"]
    assert got["Svc.go"] == ["call"]
    assert got["arrow"] == ["helper"]
    js = "function h(x) { return x; }\nclass S {\n  run() { return this.go(h(new Thing())); }\n}\n"
    assert _calls("a.js", js)["S.run"] == ["Thing", "go", "h"]


def test_go_calls_selectors_and_generics():
    src = (
        "package main\n\nimport \"fmt\"\n\n"
        "func helper(x int) int { return x }\n\n"
        "type Svc struct{}\n\n"
        "func (s *Svc) Run() int {\n"
        "\tfmt.Println(\"x\")\n"
        "\treturn s.Go(helper(1))\n"
        "}\n\n"
        "func (s *Svc) Go(v int) int { return pkg.Func[int](v) }\n"
    )
    got = {k.split(".", 1)[1]: v for k, v in _calls("a.go", src).items()}  # ctags scopes Go symbols by package
    assert got["Svc.Run"] == ["Go", "Println", "helper"]
    assert got["Svc.Go"] == ["Func"]


def test_java_calls_methods_and_constructors():
    src = (
        "class A {\n"
        "  int helper(int x) { return x; }\n"
        "  int run() {\n"
        "    List<String> l = new ArrayList<String>();\n"
        "    return this.go(helper(1));\n"
        "  }\n"
        "  int go(int v) { return Math.abs(v); }\n"
        "}\n"
    )
    got = _calls("A.java", src)
    assert got["A.run"] == ["ArrayList", "go", "helper"]
    assert got["A.go"] == ["abs"]


def test_unknown_language_and_no_symbols_skip():
    assert calls.extract_calls(b"x", "Markdown", [], "a.md") is None
    assert calls.grammar_for("TypeScript", "x.tsx") == "tsx" and calls.grammar_for("C#") == "csharp"


def _offline(monkeypatch):
    import tree_sitter_language_pack as tslp

    def boom(*a, **k):
        raise RuntimeError("offline")

    monkeypatch.setattr(calls, "_parsers", {})
    monkeypatch.setattr(tslp, "get_language_cache_only", boom)
    monkeypatch.setattr(tslp, "get_language_with_deadline", boom)


def test_missing_grammar_skips_call_extraction(monkeypatch):
    _offline(monkeypatch)
    src = b"def f():\n    return g()\n"
    pf = parse_file("f.py", src)
    assert calls.extract_calls(src, pf.language, pf.symbols, "f.py") is None
    rec = build_records(BlobInput(sha="abc", path="f.py", content=src), pf)
    assert rec["symbols"][0]["name"] == "f" and "calls" not in rec["symbols"][0]


# -- query-time resolution ---------------------------------------------------------------------
CORE = '''def helper(x):
    return normalize(x)


def normalize(x):
    return str(x).strip()


class Service:
    def run(self, x):
        return self.process(helper(x))

    def process(self, v):
        return save(v)


def recurse(n):
    return recurse(n - 1) if n else 0
'''

STORE = '''def save(v):
    return v


def helper(x):
    return x
'''

API = '''from app.core import Service


def endpoint():
    return Service().run(helper(1))
'''


@pytest.fixture
def workspace(tmp_path):
    repo = TempRepo(tmp_path / "repos" / "shop")
    repo.commit({"src/app/core.py": CORE, "src/app/store.py": STORE, "src/app/api.py": API}, "init", author="Bob")
    repo.checkout("feat/direct-save", create=True)
    repo.commit({"src/app/api.py": API.replace("Service().run(helper(1))", "save(1)")}, "direct", author="Alice")
    repo.checkout("main")
    cfg = tmp_path / "org-code-graph.yaml"
    cfg.write_text(f"database: {{path: data/graph}}\ncache_dir: data/cache\nembeddings: {{backend: hash}}\n"
                   f"sources:\n  - provider: local\n    repos: [{repo.url}]\n")
    result = runner.invoke(cli, ["sync", "-c", str(cfg)])
    assert result.exit_code == 0, result.output
    return cfg


@pytest.fixture
def app(workspace):
    a = open_app(load_config(workspace))
    yield a
    a.close()


def _id(app, path, name, branch=None):
    sid = queries.find_symbol_id(app.db, "shop", path, name, branch=branch)
    assert sid, (path, name)
    return sid


def _names(nodes):
    return sorted((n["qualified_name"], n["path"].split("/")[-1]) for n in nodes)


def test_callees_prefer_same_file_and_list_external(app):
    out = app.trace_calls(_id(app, "src/app/core.py", "Service.run"))
    assert out["repo"] == "shop" and out["branch"] == "main"
    root = out["root"]
    # helper is defined in core.py and store.py: the same-file definition wins (not ambiguous)
    assert _names(root["callees"]) == [("Service.process", "core.py"), ("helper", "core.py")]
    assert not any(c.get("ambiguous") for c in root["callees"])
    norm = app.trace_calls(_id(app, "src/app/core.py", "normalize"))["root"]
    assert norm["callees"] == [] and norm["external"] == ["str", "strip"]


def test_callees_ambiguous_and_depth(app):
    root = app.trace_calls(_id(app, "src/app/api.py", "endpoint"))["root"]
    helpers = [c for c in root["callees"] if c["name"] == "helper"]
    assert len(helpers) == 2 and all(c["ambiguous"] == 2 for c in helpers)
    assert {"Service", "Service.run"} <= {c["qualified_name"] for c in root["callees"]}
    deep = app.trace_calls(_id(app, "src/app/api.py", "endpoint"), depth=3)["root"]
    run = next(c for c in deep["callees"] if c["qualified_name"] == "Service.run")
    process = next(c for c in run["callees"] if c["qualified_name"] == "Service.process")
    assert [c["qualified_name"] for c in process["callees"]] == ["save"]
    # core.helper was already reached at hop 1 (ambiguous candidate): not expanded again
    assert any(c.get("seen") and c["name"] == "helper" for c in run["callees"])


def test_recursion_is_listed_once(app):
    root = app.trace_calls(_id(app, "src/app/core.py", "recurse"), depth=2)["root"]
    assert [c["name"] for c in root["callees"]] == ["recurse"] and root["callees"][0]["seen"]


def test_callers_depth_and_local_shadowing(app):
    out = app.trace_calls(_id(app, "src/app/store.py", "save"), direction="callers", depth=3)
    root = out["root"]
    assert _names(root["callers"]) == [("Service.process", "core.py")]
    run = root["callers"][0]["callers"]
    assert _names(run) == [("Service.run", "core.py")]
    assert _names(run[0]["callers"]) == [("endpoint", "api.py")]
    # store.helper: api.py calls the ambiguous name; core.py calls its own helper, so it is not a caller
    callers = app.trace_calls(_id(app, "src/app/store.py", "helper"), direction="callers")["root"]["callers"]
    assert _names(callers) == [("endpoint", "api.py")] and callers[0]["ambiguous"] == 2


def test_branch_and_both_directions(app):
    out = app.trace_calls(repo="shop", path="src/app/store.py", name="save", branch="feat/direct-save",
                          direction="both")
    assert out["branch"] == "feat/direct-save"
    assert ("endpoint", "api.py") in _names(out["root"]["callers"])
    assert out["root"]["callees"] == []
    assert "error" in app.trace_calls(repo="shop", path="src/app/store.py", name="nope")
    assert "error" in app.trace_calls(_id(app, "src/app/store.py", "save"), branch="nope")
    assert "error" in app.trace_calls(_id(app, "src/app/store.py", "save"), direction="up")


def test_node_cap_truncates(app):
    out = app.trace_calls(_id(app, "src/app/api.py", "endpoint"), depth=3, max_nodes=2)
    assert out["truncated"] and out["nodes"] == 2
    assert any(c.get("not_expanded") for c in out["root"]["callees"])


def test_index_version_bump_requires_reindex(workspace):
    assert INDEX_VERSION >= 3
    with open_app(load_config(workspace)) as a:
        queries.set_index_version(a.db, 2)
    with open_app(load_config(workspace)) as a:
        assert a.index_outdated and any("--reindex" in w for w in a.warnings)
        assert "warning" in a.trace_calls(_id(a, "src/app/store.py", "save"))
    assert "call relationships" in index_outdated_message(2)
    result = runner.invoke(cli, ["sync", "-c", str(workspace), "--reindex"])
    assert result.exit_code == 0, result.output
    with open_app(load_config(workspace)) as a:
        assert not a.index_outdated and not a.warnings


# -- MCP text rendering ------------------------------------------------------------------------
@pytest.fixture
def tools(app):
    return OrgCodeGraphTools(app)


def test_text_render_trace_calls(tools, app):
    sid = _id(app, "src/app/core.py", "Service.run")
    res = tools.trace_calls(sid, direction="both", depth=2)
    text, js = render("trace_calls", res), dumps(res)
    assert f"id={sid}" in text and "callees:" in text and "callers:" in text
    assert "-> method Service.process" in text and "<- function endpoint  src/app/api.py:" in text
    assert "None" not in text and len(text) < len(js)
    # same-file children show only the line range
    assert "Service.process  :13-14" in text


def test_text_render_other_tools(tools, app):
    search = tools.find_similar_implementations("save a value", top_k=5)
    text = render("find_similar_implementations", search)
    assert text.splitlines()[0] == "shop" and "None" not in text and "[]" not in text
    for hit in search["results"]:
        assert f"id={hit['id']}" in text
    assert len(text) < len(dumps(search))

    st = tools.get_repo_structure("shop", detail="full")
    text = render("get_repo_structure", st)
    assert text.startswith("shop@main") and "\n  class Service" in text and "\n    method process" in text
    assert "feat/direct-save (Alice" in text and len(text) < len(dumps(st))

    src = tools.get_symbol_source(_id(app, "src/app/store.py", "save"))
    lines = render("get_symbol_source", src).splitlines()
    assert lines[0].startswith("function save(v)  shop  src/app/store.py:1-2") and lines[1] == "1 def save(v):"

    assert render("discover_repos", tools.discover_repos()).startswith("shop")
    assert render("get_symbol_source", {"error": "nope"}) == "error: nope"
    rows = render("run_cypher", tools.run_cypher("MATCH (s:Symbol {name:'save'}) RETURN s.name AS n, s.calls AS c"))
    assert rows.splitlines()[0] == "n\tc"
    assert "index_version: " in render("status", tools.status())


def test_mcp_format_parameter(tools, app):
    server = build_server(tools)
    sid = _id(app, "src/app/store.py", "save")

    async def go():
        names = {t.name for t in await server.list_tools()}
        text = await server.call_tool("trace_calls", {"id": sid, "direction": "callers"})
        js = await server.call_tool("trace_calls", {"id": sid, "direction": "callers", "format": "json"})
        return names, text, js

    names, text, js = anyio.run(go)
    assert "trace_calls" in names
    blob = json.dumps(text, default=lambda o: getattr(o, "text", str(o)))
    assert "<- method Service.process" in blob
    blob = json.dumps(js, default=lambda o: getattr(o, "text", str(o)))
    assert '\\"callers\\"' in blob


# -- CLI ---------------------------------------------------------------------------------------
def test_cli_calls(workspace):
    with open_app(load_config(workspace)) as a:
        sid = _id(a, "src/app/store.py", "save")
    res = runner.invoke(cli, ["calls", sid, "-c", str(workspace), "--callers", "--depth", "2"])
    assert res.exit_code == 0, res.output
    assert "<- method Service.process" in res.stdout and "<- method Service.run" in res.stdout
    res = runner.invoke(cli, ["calls", "-c", str(workspace), "--repo", "shop", "--path", "src/app/api.py",
                              "--name", "endpoint", "--json"])
    assert res.exit_code == 0, res.output
    out = json.loads(res.stdout)
    assert out["direction"] == "callees" and {c["name"] for c in out["root"]["callees"]} >= {"helper", "run"}
    assert runner.invoke(cli, ["calls", "-c", str(workspace)]).exit_code == 2
    assert runner.invoke(cli, ["calls", "bogus-id", "-c", str(workspace)]).exit_code == 1


def test_trace_calls_on_store_without_call_edges(app):
    # a store indexed before v6 has Symbol.calls but no CALLS edges or CallName nodes: the fallback resolves
    sid = _id(app, "src/app/core.py", "Service.run")
    before = _names(app.trace_calls(sid)["root"]["callees"])
    app.db.query("MATCH (:Symbol)-[t:CALLS]->(:CallName) DELETE t")
    app.db.query("MATCH (c:CallName) DELETE c")
    assert _names(app.trace_calls(sid)["root"]["callees"]) == before != []
    # sync backfills the edges, so an incrementally synced old store is never half edge-based
    assert queries.backfill_call_edges(app.db) > 0
    assert queries.backfill_call_edges(app.db) == 0
    assert _names(app.trace_calls(sid)["root"]["callees"]) == before


def test_endpoint_aliases_match_in_both_directions(app):
    # backend exposes /courses/{}, the frontend calls it behind a base URL; the single ALIASES edge per pair
    # (smaller key -> larger key) must be found from either side
    helper, save = _id(app, "src/app/store.py", "helper"), _id(app, "src/app/store.py", "save")
    for exp, con in (("GET /courses/{}", "GET /api/v1/courses/{}"), ("GET /api/orders/{}", "GET /orders/{}")):
        for sid, key, rel in ((helper, exp, "EXPOSES"), (save, con, "CONSUMES")):
            method, path = key.split(" ")
            app.db.query(f"MATCH (s:Symbol {{id:$s}}) MERGE (e:Endpoint {{key:$k}}) SET e.method=$m, e.path=$p "
                         f"MERGE (s)-[:{rel}]->(e)", {"s": sid, "k": key, "m": method, "p": path})
    assert queries.materialize_endpoint_aliases(app.db) >= 2
    for exp, con in (("GET /courses/{}", "GET /api/v1/courses/{}"), ("GET /api/orders/{}", "GET /orders/{}")):
        consumers = queries.matching_endpoints(app.db, [exp], "CONSUMES")
        assert [(r["endpoint_key"], r["qualified_name"], r["fuzzy"]) for r in consumers] == [(con, "save", True)]
        exposers = queries.matching_endpoints(app.db, [con], "EXPOSES")
        assert [(r["endpoint_key"], r["qualified_name"]) for r in exposers] == [(exp, "helper")]


def test_callers_skip_a_caller_that_is_its_own_files_definition(tmp_path):
    # wrapper.save calls save(): its own file defines `save` (itself), so the call does not resolve to store.save
    repo = TempRepo(tmp_path / "repos" / "kv")
    repo.commit({"kv/store.py": "def save(v):\n    return v\n",
                 "kv/wrapper.py": "from kv import store\n\n\ndef save(v):\n    return store.save(v)\n",
                 "kv/api.py": "from kv.store import save\n\n\ndef put(v):\n    return save(v)\n"}, "init")
    cfg = tmp_path / "c.yaml"
    cfg.write_text(f"database: {{path: data/graph}}\ncache_dir: data/cache\nembeddings: {{backend: hash}}\n"
                   f"sources:\n  - provider: local\n    repos: [{repo.url}]\n")
    assert runner.invoke(cli, ["sync", "-c", str(cfg)]).exit_code == 0
    a = open_app(load_config(cfg))
    try:
        sid = queries.find_symbol_id(a.db, "kv", "kv/store.py", "save")
        callers = a.trace_calls(sid, direction="callers")["root"]["callers"]
        # put is the only caller; the call is ambiguous between the branch's two `save` definitions
        assert [(c["qualified_name"], c.get("ambiguous")) for c in callers] == [("put", 2)]
    finally:
        a.close()

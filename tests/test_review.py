"""review_changes (branch + working tree), consolidation candidates, HTTP contracts and shape hashes."""

import anyio
import pytest
from typer.testing import CliRunner

from org_code_graph.app import open_app
from org_code_graph.cli.main import app as cli
from org_code_graph.config import load_config
from org_code_graph.mcp.render import render
from org_code_graph.mcp.server import OrgCodeGraphTools, build_server
from org_code_graph.parsing.contracts import keys_match, normalize_path
from org_code_graph.parsing.ctags import ParsedSymbol
from org_code_graph.review import diff_symbols, parse_raw_diff
from org_code_graph.sync.indexer import shape_hash
from tests.fixtures.gitrepo import TempRepo

runner = CliRunner()

RETRY = '''import time


def retry_call(fn, attempts, delay):
    """Call fn until it succeeds."""
    last = None
    for i in range(attempts):
        try:
            return fn()
        except Exception as exc:
            last = exc
            time.sleep(delay * (2 ** i))
    raise last
'''

RETRY_RENAMED = '''

def retry_with_backoff(operation, max_tries, wait_s):
    """Retry an operation."""
    err = None
    for n in range(max_tries):
        try:
            return operation()
        except Exception as e:
            err = e
            time.sleep(wait_s * (2 ** n))
    raise err
'''

STORE = '''def load_course(cid):
    """Load one course."""
    row = {"id": cid}
    row["title"] = "t"
    return row


def helper_format(x):
    """Format a value."""
    return str(x).strip().lower()
'''

COURSES = '''from fastapi import FastAPI
from api.store import load_course

app = FastAPI()


@app.get("/api/courses/{course_id}")
def get_course(course_id):
    """Course endpoint."""
    return load_course(course_id)
'''

REPORT = '''from api.store import load_course, helper_format


def build_report(cid):
    """Report of a course."""
    course = load_course(cid)
    return helper_format(course)
'''

HOOK = '''export async function useCourse(id: string) {
  const res = await fetch(`${API_URL}/api/courses/${id}`);
  return res.json();
}

export async function useMissing() {
  return fetch("/api/ghosts/list", { method: "POST" });
}
'''


@pytest.fixture
def org(tmp_path):
    api = TempRepo(tmp_path / "repos" / "api")
    api.commit({"src/api/store.py": STORE, "src/api/courses.py": COURSES, "src/api/report.py": REPORT}, "init",
               author="Bob")
    api.checkout("feat/drafts", create=True)
    api.commit({"src/api/store.py": STORE.replace("def load_course(cid):", "def load_course(cid, drafts=False):")
                .replace('row["title"] = "t"', 'row["title"] = "draft" if drafts else "t"')
                .split("\n\ndef helper_format")[0] + "\n" + "\nimport time\n" + RETRY_RENAMED,
                "src/api/courses.py": COURSES.replace('"""Course endpoint."""', '"""Course endpoint (drafts)."""')},
               "drafts", author="Alice")
    api.checkout("main")
    web = TempRepo(tmp_path / "repos" / "web")
    web.commit({"src/hooks/useCourse.ts": HOOK}, "init", author="Carol")
    worker = TempRepo(tmp_path / "repos" / "worker")
    worker.commit({"src/worker/retry.py": RETRY}, "init", author="Dan")
    cfg = tmp_path / "org-code-graph.yaml"
    cfg.write_text("database: {path: data/graph}\ncache_dir: data/cache\nembeddings: {backend: hash}\n"
                   "sources:\n  - provider: local\n    org: acme\n"
                   f"    repos: [{api.url}, {web.url}, {worker.url}]\n")
    result = runner.invoke(cli, ["sync", "-c", str(cfg)])
    assert result.exit_code == 0, result.output
    return {"cfg": cfg, "api": api, "web": web, "worker": worker}


@pytest.fixture
def app_(org):
    a = open_app(load_config(org["cfg"]))
    yield a
    a.close()


# -- unit pieces -----------------------------------------------------------------------------------------
def test_normalize_and_match_paths():
    assert normalize_path("https://x.io/api/Courses/{courseId}?a=1") == "/api/courses/{}"
    assert normalize_path("${API_URL}/api/courses/${id}") == "/api/courses/{}"
    assert normalize_path("/static/app.js") is None and normalize_path("not a path") is None
    assert keys_match("GET /api/courses/{}", "GET /api/courses/{}") == 3
    assert keys_match("GET /courses/{}", "GET /api/courses/{}") == 1  # behind a base URL
    assert keys_match("POST /api/courses/{}", "GET /api/courses/{}") == 0
    assert keys_match("DELETE /api/courses/{}", "ANY /api/courses/{}") == 3


def test_shape_hash_ignores_names_and_literals():
    def sym(text):
        lines = text.strip("\n").splitlines()
        return lines, ParsedSymbol(name="f", kind="function", language="Python", start_line=1, end_line=len(lines))
    a = shape_hash(*sym(RETRY.split("\n\n\n", 1)[1]))
    b = shape_hash(*sym(RETRY_RENAMED))
    assert a and a == b
    assert shape_hash(*sym("def f():\n    return 1\n")) is None  # too small to be a meaningful clone


def test_diff_symbols_statuses():
    base = [{"qualified_name": "a", "kind": "function", "body_hash": "1", "signature": "(x)", "start_line": 1},
            {"qualified_name": "b", "kind": "function", "body_hash": "2", "signature": "()", "start_line": 5}]
    head = [{"qualified_name": "a", "kind": "function", "body_hash": "9", "signature": "(x, y)", "start_line": 1},
            {"qualified_name": "c", "kind": "function", "body_hash": "3", "signature": "()", "start_line": 9}]
    got = {(e["status"], (e.get("head") or e.get("base"))["qualified_name"]): e for e in diff_symbols(base, head)}
    assert set(got) == {("modified", "a"), ("removed", "b"), ("added", "c")}
    assert got[("modified", "a")].get("signature_changed")


def test_parse_raw_diff_with_rename():
    raw = (b":100644 100644 " + b"a" * 40 + b" " + b"b" * 40 + b" M\x00src/x.py\x00"
           b":100644 100644 " + b"c" * 40 + b" " + b"d" * 40 + b" R087\x00old.py\x00new.py\x00"
           b":000000 100644 " + b"0" * 40 + b" " + b"e" * 40 + b" A\x00add.py\x00")
    numstat = b"3\t1\tsrc/x.py\x002\t2\t\x00old.py\x00new.py\x005\t0\tadd.py\x00"
    ch = {c.path: c for c in parse_raw_diff(raw, numstat)}
    assert ch["new.py"].status == "R" and ch["new.py"].old_path == "old.py" and ch["new.py"].added == 2
    assert ch["add.py"].old_sha is None and ch["add.py"].added == 5 and ch["src/x.py"].deleted == 1


# -- indexed contracts -------------------------------------------------------------------------------------
def test_endpoints_link_front_and_back(app_):
    out = app_.endpoints("/api/courses/{id}")
    ep = next(e for e in out["endpoints"] if e["key"] == "GET /api/courses/{}")
    assert ep["exposed_by"][0]["repo"] == "acme/api" and ep["exposed_by"][0]["qualified_name"] == "get_course"
    assert ep["consumers"][0]["repo"] == "acme/web" and ep["cross_repo"]
    missing = app_.endpoints(unmatched=True)
    assert [u["calls"] for u in missing["unmatched"]] == ["POST /api/ghosts/list"]
    assert "GET /api/courses/{}" in render("trace_endpoint", out)


def test_consolidation_finds_cross_repo_clone(org):
    # put the renamed copy on api's main so both copies are on default branches
    org["api"].commit({"src/api/retry.py": "import time\n" + RETRY_RENAMED}, "copy", author="Bob")
    assert runner.invoke(cli, ["sync", "-c", str(org["cfg"])]).exit_code == 0
    with open_app(load_config(org["cfg"])) as a:
        out = a.consolidation_candidates(min_lines=5)
    cl = next(c for c in out["clusters"] if c["cross_repo"])
    names = {m["qualified_name"] for m in cl["members"]}
    assert names == {"retry_call", "retry_with_backoff"} and cl["match"] == "clone"
    assert set(cl["repos"]) == {"acme/api", "acme/worker"}
    assert "shared package" in cl["suggestion"]
    assert "retry_with_backoff" in render("find_consolidation_candidates", out)


# -- review_changes ------------------------------------------------------------------------------------------
def test_review_branch(app_):
    out = app_.review_changes(repo="api", branch="feat/drafts")
    assert "error" not in out, out
    status = {(s["status"], s["qualified_name"]) for s in out["symbols"]}
    assert ("modified", "load_course") in status and ("removed", "helper_format") in status
    assert ("added", "retry_with_backoff") in status and ("modified", "get_course") in status
    load = next(s for s in out["symbols"] if s["qualified_name"] == "load_course")
    assert load["old_signature"] == "(cid)" and load["signature"] == "(cid, drafts=False)"
    impact = {i["qualified_name"]: i for i in out["impact"]}
    assert impact["helper_format"]["risk"] == "removed but still called"
    assert impact["helper_format"]["callers"][0]["qualified_name"] == "build_report"
    assert impact["load_course"]["risk"] == "signature changed: check call sites"
    # get_course (courses.py) is changed by the branch too: counted as updated in the diff
    assert [c["qualified_name"] for c in impact["load_course"]["callers"]] == ["build_report"]
    assert impact["load_course"]["callers_in_diff"] == 1
    dup = next(d for d in out["duplicates"] if d["qualified_name"] == "retry_with_backoff")
    assert dup["matches"][0]["repo"] == "acme/worker" and dup["matches"][0]["match"] == "clone"
    exposed = {e["key"]: e for e in out["contracts"]["exposed"]}
    ep = exposed["GET /api/courses/{}"]
    assert ep["status"] == "handler modified" and ep["consumers"][0]["repo"] == "acme/web"
    text = render("review_changes", out)
    assert "removed but still called" in text and "retry_call" in text and "acme/web" in text
    assert out["diff_tokens"] > 0


def test_review_worktree_uncommitted(app_, org):
    api = org["api"]
    (api.path / "src/api/report.py").write_text(REPORT + '''

def export_report(cid):
    """Export a report."""
    return fetch_json("/api/reports/" + str(cid))
''')
    (api.path / "src/api/new_module.py").write_text("import time\n" + RETRY_RENAMED)  # untracked
    out = app_.review_changes(path=str(api.path))
    assert "error" not in out, out
    assert out["mode"] == "worktree" and out["repo"] == "acme/api"
    added = {s["qualified_name"] for s in out["symbols"] if s["status"] == "added"}
    assert {"export_report", "retry_with_backoff"} <= added
    dup = next(d for d in out["duplicates"] if d["qualified_name"] == "retry_with_backoff")
    assert any(m["repo"] == "acme/worker" for m in dup["matches"])
    # Alice's branch already adds retry_with_backoff: overlap with work in progress
    ov = next(o for o in out["overlap"] if o["qualified_name"] == "retry_with_backoff")
    assert ov["matches"][0]["branch"] == "feat/drafts" and ov["matches"][0]["author"] == "Alice"


def test_review_errors(app_):
    assert "error" in app_.review_changes()
    assert "not indexed" in app_.review_changes(repo="nope", branch="x")["error"]
    assert "error" in app_.review_changes(repo="api", branch="no-such-branch")


def test_mcp_new_tools(app_):
    tools = OrgCodeGraphTools(app_)
    names = {t.name for t in anyio.run(build_server(tools).list_tools)}
    assert {"review_changes", "find_consolidation_candidates", "trace_endpoint"} <= names
    text = render("review_changes", tools.review_changes(repo="api", branch="feat/drafts"))
    assert text.startswith("review acme/api")


def test_cli_new_commands(org):
    cfg = str(org["cfg"])
    r = runner.invoke(cli, ["review", "-c", cfg, "--repo", "api", "--branch", "feat/drafts"])
    assert r.exit_code == 0, r.output
    assert "helper_format" in r.output
    r = runner.invoke(cli, ["endpoints", "-c", cfg, "courses"])
    assert r.exit_code == 0 and "acme/web" in r.output, r.output
    r = runner.invoke(cli, ["duplicates", "-c", cfg, "--min-lines", "5"])
    assert r.exit_code == 0, r.output


def test_viz_contracts_view(app_, tmp_path):
    from org_code_graph.viz import write_view

    _, vg = write_view(app_.db, tmp_path / "contracts.html", preset="contracts")
    captions = {n.caption for n in vg.nodes}
    assert "GET /api/courses/{}" in captions and "useCourse" in captions and "get_course" in captions


# -- regressions from review ----------------------------------------------------------------------------------
def _endpoints(path, code):
    from org_code_graph.parsing.contracts import extract_endpoints
    from org_code_graph.parsing.ctags import parse_files

    pf = parse_files([(path, code.encode())])[0]
    return {s.qualified_name: e for s, e in zip(pf.symbols, extract_endpoints(code.encode(), pf.language, pf.symbols)) if e}


def test_endpoint_receivers_and_false_positives():
    ts = _endpoints("a.ts", """
class S { start() { this.app.get('/health', h); this.config.get('app/settings'); } }
function routes() { apiRouter.get('/api/x', h); userRouter.post('/api/users', create); }
function c() { const r = requests.Session(); r.get('/api/items'); this.http.get('/api/me'); }
function h() {}
function create() {}
""")
    assert ts["h"] == {"exposes": ["GET /health", "GET /api/x"]}
    assert ts["create"] == {"exposes": ["POST /api/users"]}
    assert ts["c"] == {"consumes": ["GET /api/me"]}  # r.get without a handler is not a server
    assert "S.start" not in ts  # this.app.get is a route, this.config.get('app/settings') is nothing
    cs = _endpoints("b.cs", """
public class Svc {
    public async Task Run() {
        var a = await _cache.GetStringAsync("userProfile");
        await _repo.DeleteAsync("tenantKey");
        var b = await _httpClient.GetAsync("api/courses");
    }
}
""")
    assert cs["Svc.Run"] == {"consumes": ["GET /api/courses"]}
    py = _endpoints("c.py", '''
router = APIRouter(prefix="/api/courses")

@router.get("/{course_id}")
def get_course(course_id):
    return 1
''')
    assert py["get_course"] == {"exposes": ["GET /api/courses/{}"]}


def test_route_only_change_is_a_contract_change():
    base = [{"qualified_name": "f", "kind": "function", "body_hash": "1", "signature": "()", "start_line": 3,
             "exposes": ["GET /api/old"]}]
    head = [dict(base[0], exposes=["GET /api/new"])]
    (entry,) = diff_symbols(base, head)
    assert entry["status"] == "modified" and entry.get("contract_changed")


def test_removed_symbol_still_called_from_changed_file(tmp_path):
    repo = TempRepo(tmp_path / "repos" / "svc")
    repo.commit({"svc/core.py": STORE, "svc/report.py": REPORT.replace("api.store", "svc.core")}, "init")
    repo.checkout("feat/cleanup", create=True)
    # helper_format removed; report.py changes for another reason but still calls it
    repo.commit({"svc/core.py": STORE.split("\n\ndef helper_format")[0] + "\n",
                 "svc/report.py": REPORT.replace("api.store", "svc.core").replace('"""Report of a course."""',
                                                                                   '"""Report (v2)."""')}, "cleanup")
    repo.checkout("main")
    cfg = tmp_path / "org-code-graph.yaml"
    cfg.write_text("database: {path: data/graph}\ncache_dir: data/cache\nembeddings: {backend: hash}\n"
                   f"sources:\n  - provider: local\n    repos: [{repo.url}]\n")
    assert runner.invoke(cli, ["sync", "-c", str(cfg)]).exit_code == 0
    with open_app(load_config(cfg)) as a:
        out = a.review_changes(repo="svc", branch="feat/cleanup")
    impact = {i["qualified_name"]: i for i in out["impact"]}
    assert impact["helper_format"]["risk"] == "removed but still called"
    assert impact["helper_format"]["callers"][0]["in_diff"] is True
    r = runner.invoke(cli, ["review", "-c", str(cfg), "--repo", "svc", "--branch", "feat/cleanup",
                            "--fail-on", "removed-called"])
    assert r.exit_code == 1


def test_csharp_methods_missed_by_ctags_are_recovered():
    code = '''[ApiController]
[Route("api/analytics")]
public sealed class AnalyticsController : ControllerBase
{
    /// <summary>General report.</summary>
    [HttpGet("general-report")]
    [ProducesResponseType(StatusCodes.Status400BadRequest)]
    public async Task<ActionResult<ReportDto>> GetGeneralReport(
        [FromQuery] Guid? programManagerUserId = null,
        [FromQuery] int? institutionId = null,
        CancellationToken cancellationToken = default)
    {
        return Ok(await _mediator.Send(new Query(programManagerUserId), cancellationToken));
    }
}
'''
    eps = _endpoints("AnalyticsController.cs", code)
    assert eps["AnalyticsController.GetGeneralReport"] == {"exposes": ["GET /api/analytics/general-report"]}


# -- consolidation filters and clustering (unit, no index) ---------------------------------------------------
class _FakeEmbedder:
    dim = 2


class _FakeApp:
    db = None
    embedder = _FakeEmbedder()


def _row(i, name, path, repo="acme/api", language="Python", qn=None, **kw):
    return {"id": f"s{i}", "name": name, "qualified_name": qn or name, "repo": repo, "path": path,
            "language": language, "kind": "method", "loc": 10, "start_line": 1, "end_line": 10, **kw}


def _consolidate(monkeypatch, rows, embeddings=None, edges=True, **kw):
    from org_code_graph import consolidate
    from org_code_graph.db import queries

    monkeypatch.setattr(queries, "default_branch_symbols", lambda *a, **k: rows)

    def fake_similar_pairs(db, ids, min_score):
        # stands in for the sync-time SIMILAR_TO edges: pairs of embedded symbols above min_score
        out = []
        if embeddings:
            have = [i for i in ids if i in embeddings]
            for x, a in enumerate(have):
                for b in have[x + 1:]:
                    dot = sum(p * q for p, q in zip(embeddings[a], embeddings[b]))
                    na = sum(p * p for p in embeddings[a]) ** 0.5
                    nb = sum(q * q for q in embeddings[b]) ** 0.5
                    score = (1 + dot / (na * nb)) / 2
                    if score >= min_score:
                        out.append({"src": a, "dst": b, "score": round(score, 4)})
        return out

    monkeypatch.setattr(queries, "similar_pairs", fake_similar_pairs)
    monkeypatch.setattr(queries, "has_similarity_edges", lambda db: edges)
    monkeypatch.setattr(queries, "symbol_embeddings", lambda db, ids: {i: embeddings[i] for i in ids
                                                                       if embeddings and i in embeddings})
    return consolidate.find_consolidation_candidates(_FakeApp(), min_lines=1, **kw)


def test_is_constructor_and_generated_paths():
    from org_code_graph.consolidate import _GENERATED_PATH, _is_constructor

    assert _is_constructor({"name": "Foo", "qualified_name": "Ns.Foo.Foo(int x)", "language": "C#"})
    assert _is_constructor({"name": "Foo", "qualified_name": "Foo::Foo", "language": "C++"})
    assert _is_constructor({"name": "CreateCourseCommand", "qualified_name": "CreateCourseCommand", "language": "C#"})
    assert not _is_constructor({"name": "CreateCourseCommand", "qualified_name": "CreateCourseCommand",
                                "language": "Python"})
    assert not _is_constructor({"name": "Handle", "qualified_name": "Ns.Handler.Handle", "language": "C#"})
    for p in ("src/Migrations/20240101_Init.cs", "Infra/AppDbContextModelSnapshot.cs", "Form1.Designer.cs",
              "obj/Foo.g.cs", "src/shared/api/client/generated/sdk.gen.ts", "proto/user_pb2.py", "proto/user_pb2_grpc.py",
              "api/user.pb.go", "types/index.d.ts", "src/MIGRATIONS/x.cs"):
        assert _GENERATED_PATH.search(p), p
    for p in ("src/api/migrate.py", "src/generator.ts", "src/Services/CourseService.cs"):
        assert not _GENERATED_PATH.search(p), p


def test_consolidation_skips_constructors_generated_and_dot_dirs(monkeypatch):
    rows = [_row(1, "Run", ".github/scripts/a.py", body_hash="h"), _row(2, "Run", ".agents/b.py", body_hash="h"),
            _row(3, "Up", "src/Migrations/1_Init.cs", language="C#", body_hash="m"),
            _row(4, "Up", "src/Migrations/2_More.cs", language="C#", body_hash="m"),
            _row(5, "Svc", "src/a/Svc.cs", language="C#", qn="A.Svc.Svc", shape_hash="c"),
            _row(6, "Svc", "src/b/Svc.cs", language="C#", qn="B.Svc.Svc", shape_hash="c")]
    out = _consolidate(monkeypatch, rows, min_score=2)
    assert out["clusters_found"] == 0 and out["symbols_compared"] == 0
    out = _consolidate(monkeypatch, rows, min_score=2, include_hidden=True)
    assert out["clusters_found"] == 1
    assert {m["path"] for m in out["clusters"][0]["members"]} == {".github/scripts/a.py", ".agents/b.py"}


def test_consolidation_clone_groups_stay_within_one_language(monkeypatch):
    rows = [_row(1, "f", "a.py", shape_hash="x"), _row(2, "g", "b.ts", language="TypeScript", shape_hash="x"),
            _row(3, "h", "c.ts", language="TypeScript", shape_hash="x")]
    out = _consolidate(monkeypatch, rows, min_score=2)
    assert out["clusters_found"] == 1
    cl = out["clusters"][0]
    assert cl["languages"] == ["TypeScript"] and cl["match"] == "clone" and cl["size"] == 2


def test_similar_clusters_are_size_capped(monkeypatch):
    from org_code_graph.consolidate import MAX_SIMILAR_CLUSTER

    n = MAX_SIMILAR_CLUSTER + 3
    rows = [_row(i, f"f{i}", f"m{i}.py") for i in range(n)]
    out = _consolidate(monkeypatch, rows, embeddings={f"s{i}": [1.0, 0.0] for i in range(n)}, min_score=0.9)
    sizes = [c["size"] for c in out["clusters"]]
    assert sizes and all(s <= MAX_SIMILAR_CLUSTER for s in sizes)
    assert all(c["match"] == "similar" for c in out["clusters"])
    # exact copies are not held to the similarity cap
    rows = [_row(i, f"f{i}", f"m{i}.py", body_hash="same") for i in range(n)]
    out = _consolidate(monkeypatch, rows, min_score=2)
    assert [c["size"] for c in out["clusters"]] == [n]


def test_similar_pairs_fall_back_to_embeddings_without_edges(monkeypatch):
    # a store synced before v6 has no SIMILAR_TO edges, and a min_score below the store floor is not covered
    # by them: both score the stored embeddings instead of reporting no similar code
    emb = {"s0": [1.0, 0.0], "s1": [1.0, 0.05], "s2": [0.0, 1.0]}
    rows = [_row(i, f"f{i}", f"m{i}.py") for i in range(3)]
    for kw in ({"edges": False, "min_score": 0.95}, {"edges": True, "min_score": 0.5}):
        out = _consolidate(monkeypatch, rows, embeddings=emb, **kw)
        similar = [c for c in out["clusters"] if c["match"] == "similar"]
        assert similar, kw
        assert {m["id"] for m in similar[0]["members"]} >= {"s0", "s1"}, kw


# -- C# supplement --------------------------------------------------------------------------------------------
def test_supplement_csharp_adds_only_missing_methods_with_ctags_scope():
    from org_code_graph.parsing.calls import get_parser
    from org_code_graph.parsing.supplement import supplement_csharp

    if get_parser("csharp") is None:
        pytest.skip("tree-sitter C# grammar not available")
    code = '''namespace Api;
public class Svc
{
    public Svc(int x) { }
    public int Known() => 1;
    public int Missing(
        [FromQuery] int? a = null)
    {
        int Local() => 2;
        return Local();
    }
}
'''
    lines = code.splitlines()
    ctags = [ParsedSymbol("Svc", "class", "C#", 2, 12, scope="Api"),
             ParsedSymbol("Known", "method", "C#", 5, 5, scope="Api.Svc")]
    out = supplement_csharp(code.encode(), ctags, lines)
    by_name = {(s.name, s.start_line): s for s in out}
    assert ("Known", 5) in by_name and sum(1 for s in out if s.name == "Known") == 1
    assert by_name[("Missing", 6)].qualified_name == "Api.Svc.Missing"
    assert by_name[("Missing", 6)].kind == "method" and "[FromQuery] int? a = null" in by_name[("Missing", 6)].signature
    assert by_name[("Svc", 4)].kind == "method"  # constructor recovered
    assert ("Local", 9) in by_name
    assert [s.start_line for s in out] == sorted(s.start_line for s in out)
    # nothing missing: the same list comes back
    assert supplement_csharp(b"class A { }", [ParsedSymbol("A", "class", "C#", 1, 1)], ["class A { }"]) \
        == [ParsedSymbol("A", "class", "C#", 1, 1)]

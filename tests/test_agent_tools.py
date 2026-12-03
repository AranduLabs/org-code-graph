"""Agent-facing features: get_symbol_source / `show`, compact grouped results, repo structure filters."""

import json
import shutil

import anyio
import pytest
from typer.testing import CliRunner

from org_code_graph.app import open_app
from org_code_graph.cli.main import app as cli
from org_code_graph.config import load_config
from org_code_graph.db.queries import is_test_path
from org_code_graph.mcp.server import INSTRUCTIONS, OrgCodeGraphTools, build_server, compact_hits, dumps, prune
from tests.fixtures.gitrepo import TempRepo

runner = CliRunner()

BILLING = '''import typing as t


class Billing:
    """Billing operations for customer accounts."""

    def charge(self, account_id, amount):
        """Charge an amount to a customer account."""
        return {"account": account_id, "amount": amount}

    def refund(self, account_id, amount):
        """Refund an amount to a customer account."""
        return {"account": account_id, "amount": -amount}


def format_invoice(invoice):
    """Render an invoice as text."""
    return str(invoice)
'''

TEST_BILLING = '''def test_charge():
    """Charging works."""
    assert True
'''


@pytest.fixture
def workspace(tmp_path):
    repo = TempRepo(tmp_path / "repos" / "payments")
    repo.commit({"src/payments/billing.py": BILLING, "tests/test_billing.py": TEST_BILLING,
                 "web/cart.spec.ts": "export function cartSpec() {}\n", "README.md": "# payments\n"},
                "init", author="Bob")
    repo.checkout("feat/charge-fees", create=True)
    # same Billing.charge, different body (new blob) and shifted lines
    repo.commit({"src/payments/billing.py": BILLING.replace('"""Billing operations', '\n    FEE = 1\n    """Billing')
                 .replace('"amount": amount}', '"amount": amount + self.FEE}')}, "fees", author="Alice")
    repo.checkout("main")
    cfg = tmp_path / "org-code-graph.yaml"
    cfg.write_text(f"database: {{path: data/graph}}\ncache_dir: data/cache\nembeddings: {{backend: hash}}\n"
                   f"sources:\n  - provider: local\n    repos: [{repo.url}]\n")
    result = runner.invoke(cli, ["sync", "-c", str(cfg)])
    assert result.exit_code == 0, result.output
    return cfg


@pytest.fixture
def tools(workspace):
    a = open_app(load_config(workspace))
    yield OrgCodeGraphTools(a)
    a.close()


def _charge_hit(tools):
    res = tools.find_similar_implementations("Charge an amount to a customer account", top_k=10)
    return next(r for r in res["results"] if r["name"] == "charge"), res


# -- get_symbol_source ---------------------------------------------------------------
def test_get_symbol_source_by_id(tools):
    hit, _ = _charge_hit(tools)
    out = tools.get_symbol_source(hit["id"])
    assert out["qualified_name"] == "Billing.charge" and out["repo"] == "payments"
    assert out["path"] == "src/payments/billing.py" and out["language"] == "Python"
    assert out["source"].lstrip().startswith("def charge(self, account_id, amount):")
    assert "def refund" not in out["source"] and "class Billing" not in out["source"]
    assert out["lines"] == f"{out['start_line']}-{out['end_line']}" and "truncated" not in out

    cls = tools.get_symbol_source(repo="payments", path="src/payments/billing.py", name="Billing")
    assert cls["source"].startswith("class Billing:") and "def refund" in cls["source"]
    capped = tools.get_symbol_source(repo="payments", path="src/payments/billing.py", name="Billing", max_lines=3)
    assert len(capped["source"].split("\n")) == 3 and "showing 3 of" in capped["truncated"]
    ctx = tools.get_symbol_source(hit["id"], context=2)
    first, last = map(int, ctx["lines"].split("-"))
    assert first == out["start_line"] - 2 and last == out["end_line"] + 2


def test_get_symbol_source_by_name_and_branch(tools):
    main = tools.get_symbol_source(repo="payments", path="src/payments/billing.py", name="Billing.charge")
    assert "self.FEE" not in main["source"] and main["branches"] == ["main"]
    feat = tools.get_symbol_source(repo="payments", path="/src/payments/billing.py", name="Billing.charge",
                                   branch="feat/charge-fees")
    assert "self.FEE" in feat["source"] and feat["branches"] == ["feat/charge-fees"]
    plain = tools.get_symbol_source(repo="payments", path="src/payments/billing.py", name="format_invoice")
    assert plain["source"].startswith("def format_invoice(invoice):")
    assert "error" in tools.get_symbol_source(repo="payments", path="src/payments/billing.py", name="nope")
    assert "error" in tools.get_symbol_source(id="deadbeef:function::x:1")
    assert "error" in tools.get_symbol_source(repo="payments")


def test_get_symbol_source_without_mirror(tools, workspace):
    hit, _ = _charge_hit(tools)
    shutil.rmtree(workspace.parent / "data" / "cache" / "repos")
    out = tools.get_symbol_source(hit["id"])
    assert "org-code-graph sync" in out["error"] and "payments" in out["error"]


# -- compact, grouped results -----------------------------------------------------------
def test_search_groups_versions_of_the_same_symbol(tools):
    hit, res = _charge_hit(tools)
    assert sum(1 for r in res["results"] if r["name"] == "charge") == 1
    branches = {l["branch"] for l in hit["locations"]}
    assert branches == {"main", "feat/charge-fees"}
    feat = next(l for l in hit["locations"] if l["branch"] == "feat/charge-fees")
    main = next(l for l in hit["locations"] if l["branch"] == "main")
    assert main["default"] is True and "author" not in main
    assert feat["author"] == "Alice" and len(feat["updated"]) == 10
    # versions on other lines say so; nothing heavy left in the payload
    assert any("start_line" in l for l in hit["locations"])
    assert "commit_sha" not in json.dumps(res) and "scope" not in hit
    # "import typing as t" is not a symbol
    assert "t" not in {r["name"] for r in res["results"]}
    # the best version's id is readable
    assert "def charge" in tools.get_symbol_source(hit["id"])["source"]


def test_compact_hits_caps_locations_and_descriptions():
    hit = {"id": "x", "name": "f", "qualified_name": "f", "kind": "function", "scope": "", "signature": "()",
           "description": "word " * 100, "start_line": 1, "end_line": 2, "language": "Python", "repo": "r",
           "score": 0.9, "locations": [{"branch": f"b{i}", "path": "a.py", "is_default": i == 0, "author": "A",
                                        "updated_at": "2026-01-02T03:04:05Z", "commit_sha": "c" * 40}
                                       for i in range(8)]}
    (c,) = compact_hits([hit])
    assert len(c["locations"]) == 5 and c["more_locations"] == 3
    assert len(c["description"]) <= 200 and c["description"].endswith("…")
    assert "qualified_name" not in c and "scope" not in c
    assert c["locations"][1] == {"branch": "b1", "path": "a.py", "author": "A", "updated": "2026-01-02"}


def test_dumps_is_compact_and_prunes_empty_fields():
    assert prune({"a": None, "b": "", "c": [], "d": {}, "e": False, "f": 0, "g": [{"x": None, "y": 1}]}) == \
        {"e": False, "f": 0, "g": [{"y": 1}]}
    text = dumps({"a": [1, 2], "b": None, "c": {"d": ""}})
    assert text == '{"a":[1,2]}'


# -- repo structure ---------------------------------------------------------------------
def test_is_test_path():
    for p in ("tests/test_x.py", "pkg/test/util.go", "test_app.py", "foo_test.go", "a/b.spec.ts", "x.test.js",
              "conftest.py", "web/__tests__/a.js"):
        assert is_test_path(p), p
    for p in ("src/app.py", "src/testing_utils.py", "latest.py", "contest/x.py"):
        assert not is_test_path(p), p


def test_repo_structure_filters_and_detail(tools):
    out = tools.get_repo_structure("payments")
    paths = {f["path"] for f in out["files"]}
    assert paths == {"src/payments/billing.py", "README.md"}  # tests skipped by default
    billing = next(f for f in out["files"] if f["path"].endswith("billing.py"))
    assert [s["name"] for s in billing["symbols"]] == ["Billing", "format_invoice"]  # outline: no methods
    assert all("members" not in s for s in billing["symbols"])
    assert "commit_sha" not in json.dumps(out["branches"])

    full = tools.get_repo_structure("payments", detail="full", path_prefix="src/")
    (billing,) = full["files"]
    cls = billing["symbols"][0]
    assert cls["name"] == "Billing" and [m["name"] for m in cls["members"]] == ["charge", "refund"]
    assert cls["members"][0]["signature"] == "(self, account_id, amount)"

    files = tools.get_repo_structure("payments", detail="files", include_tests=True)
    counts = {f["path"]: f["symbols"] for f in files["files"]}
    assert counts["src/payments/billing.py"] == 4 and counts["tests/test_billing.py"] == 1
    assert "web/cart.spec.ts" in counts and counts["README.md"] == 0

    feat = tools.get_repo_structure("payments", branch="feat/charge-fees", path_prefix="src/payments")
    assert feat["branch"] == "feat/charge-fees" and len(feat["files"]) == 1
    capped = tools.get_repo_structure("payments", include_tests=True, max_files=2)
    assert len(capped["files"]) == 2 and capped["truncated"] and capped["total_files"] == 4
    assert "error" in tools.get_repo_structure("payments", detail="everything")


# -- MCP wiring + CLI ---------------------------------------------------------------------
def test_mcp_registers_get_symbol_source_and_returns_compact_json(tools):
    server = build_server(tools)
    hit, _ = _charge_hit(tools)

    async def go():
        names = {t.name for t in await server.list_tools()}
        res = await server.call_tool("get_symbol_source", {"id": hit["id"]})
        return names, res

    names, res = anyio.run(go)
    assert "get_symbol_source" in names
    text = json.dumps(res, default=lambda o: getattr(o, "text", str(o)))
    assert "def charge" in text
    raw = tools.find_similar_implementations("charge customer", top_k=3)
    assert "\n" not in dumps(raw) and ": " not in dumps(raw)[:50]
    for word in ("find_similar_implementations", "check_branch_overlap", "get_symbol_source", "path_prefix",
                 "run_cypher"):
        assert word in INSTRUCTIONS


def test_mcp_instruction_cypher_examples_run(tools):
    from org_code_graph.mcp import server as srv

    examples = [
        "MATCH (:Repository {full_name:'payments'})-[:HAS_BRANCH]->(:Branch {is_default:true})"
        "-[c:CONTAINS_FILE]->(:FileBlob)-[:DEFINES]->(s:Symbol {kind:'class'}) "
        "RETURN c.path AS path, count(s) AS classes ORDER BY classes DESC LIMIT 20",
        "MATCH (:Repository {full_name:'payments'})-[:HAS_BRANCH]->(:Branch {is_default:true})"
        "-[c:CONTAINS_FILE]->(:FileBlob)-[:DEFINES]->(s:Symbol) WHERE c.path = 'src/payments/billing.py' "
        "RETURN s.id, s.qualified_name, s.kind, s.start_line ORDER BY s.start_line",
        "MATCH (r:Repository)-[:HAS_BRANCH]->(b:Branch) WHERE NOT b.is_default "
        "RETURN b.author AS author, collect(r.full_name + ':' + b.name) AS branches ORDER BY size(branches) DESC",
    ]
    assert "count(s) AS classes" in srv.INSTRUCTIONS
    out = [tools.run_cypher(q) for q in examples]
    assert out[0]["rows"] == [{"path": "src/payments/billing.py", "classes": 1}]
    assert [r["s.qualified_name"] for r in out[1]["rows"]] == ["Billing", "Billing.charge", "Billing.refund",
                                                               "format_invoice"]
    assert out[2]["rows"] == [{"author": "Alice", "branches": ["payments:feat/charge-fees"]}]


def _invoke(*args):
    result = runner.invoke(cli, [str(a) for a in args], env={"COLUMNS": "200"})
    assert result.exit_code == 0, result.output
    return result.stdout


def test_cli_show(workspace):
    hits = json.loads(_invoke("search", "Charge an amount to a customer account", "-c", workspace, "--json"))
    sid = next(h["id"] for h in hits if h["name"] == "charge")
    text = _invoke("show", sid, "-c", workspace)
    assert "Billing.charge" in text and "def charge" in text and "src/payments/billing.py" in text

    out = json.loads(_invoke("show", "-c", workspace, "--repo", "payments", "--path", "src/payments/billing.py",
                             "--name", "Billing.charge", "--branch", "feat/charge-fees", "--json"))
    assert "self.FEE" in out["source"]
    assert runner.invoke(cli, ["show", "-c", str(workspace)]).exit_code == 2
    assert runner.invoke(cli, ["show", "nope:x", "-c", str(workspace)]).exit_code == 1

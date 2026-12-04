import json
import sys

import anyio
import pytest
from typer.testing import CliRunner

from org_code_graph.app import assert_read_only_cypher, open_app
from org_code_graph.cli.main import app as cli
from org_code_graph.config import load_config
from org_code_graph.mcp.server import OrgCodeGraphTools, build_server
from tests.fixtures.gitrepo import TempRepo

runner = CliRunner()

BILLING = '''
class Billing:
    """Billing operations for customer accounts."""

    def charge(self, account_id, amount):
        """Charge an amount to a customer account."""
        return {"account": account_id, "amount": amount}
'''

RETRY = '''
import time


def retry_payment(payment_id, attempts=3):
    """Retry a failed payment with exponential backoff."""
    for i in range(attempts):
        time.sleep(2 ** i)
    return True
'''


@pytest.fixture
def workspace(tmp_path):
    repo = TempRepo(tmp_path / "repos" / "payments")
    repo.commit({"billing.py": BILLING, "Dockerfile": "FROM python\n"}, "init", author="Bob")
    repo.checkout("feat/payment-retry", create=True)
    repo.commit({"retry.py": RETRY}, "retry", author="Alice")
    repo.checkout("main")
    cfg = tmp_path / "org-code-graph.yaml"
    cfg.write_text(f"""
database: {{path: data/graph}}
cache_dir: data/cache
embeddings: {{backend: hash}}
sources:
  - provider: local
    repos: [{repo.url}]
""")
    return cfg


def invoke(*args):
    result = runner.invoke(cli, [str(a) for a in args])
    assert result.exit_code == 0, result.output
    return result.output


@pytest.fixture
def seeded(workspace):
    invoke("sync", "-c", workspace)
    return workspace


def test_init_scaffolds_config(tmp_path):
    target = tmp_path / "org-code-graph.yaml"
    invoke("init", "--path", target)
    assert "sources:" in target.read_text()
    assert runner.invoke(cli, ["init", "--path", str(target)]).exit_code == 1
    assert load_config(target).sources[0].provider == "github"


def test_cli_sync_status_search_overlap(seeded):
    out = json.loads(invoke("sync", "-c", seeded, "--json"))
    assert out["branches_unchanged"] == 2 and out["blobs_indexed"] == 0  # incremental

    st = json.loads(invoke("status", "-c", seeded, "--json"))
    assert st["Repository"] == 1 and st["Branch"] == 2 and st["Symbol"] == 3 and st["last_synced_at"]

    hits = json.loads(invoke("search", "retry failed payment", "-c", seeded, "--json"))
    assert hits[0]["name"] == "retry_payment"
    hits = json.loads(invoke("search", "retry failed payment", "-c", seeded, "--branches", "main", "--json"))
    assert "retry_payment" not in {h["name"] for h in hits}

    ov = json.loads(invoke("overlap", "retry failed payment", "-c", seeded, "--min-score", "0", "--json"))
    assert ov[0]["name"] == "retry_payment"
    assert ov[0]["locations"][0]["author"] == "Alice"

    text = invoke("overlap", "retry failed payment", "-c", seeded, "--min-score", "0")
    assert "feat/payment-retry" in text and "Alice" in text
    text = invoke("search", "charge customer", "-c", seeded)
    assert "Billing.charge" in text
    repos = json.loads(invoke("repos", "-c", seeded, "--json"))
    assert repos[0]["full_name"] == "payments" and "docker" in repos[0]["topics"]
    assert runner.invoke(cli, ["search", "x", "-c", str(seeded), "--branches", "bogus"]).exit_code == 2


def test_cli_adhoc_source(tmp_path, workspace):
    repo_path = load_config(workspace).sources[0].repos[0]
    out = json.loads(invoke("sync", "--db", tmp_path / "adhoc", "-c", workspace,
                            "--provider", "local", "--repo", repo_path, "--json"))
    assert out["repos_checked"] == 1 and out["branches_updated"] == 2


@pytest.fixture
def tools(seeded):
    a = open_app(load_config(seeded))
    yield OrgCodeGraphTools(a)
    a.close()


def test_mcp_tool_handlers(tools):
    repos = tools.discover_repos(topic="docker")
    assert repos["count"] == 1
    assert tools.discover_repos(language="go")["count"] == 0

    sim = tools.find_similar_implementations("retry failed payment", top_k=3)
    assert sim["results"][0]["name"] == "retry_payment"
    assert "embedding" not in json.dumps(sim)
    main_only = tools.find_similar_implementations("retry failed payment", include_feature_branches=False)
    assert "retry_payment" not in {r["name"] for r in main_only["results"]}

    ov = tools.check_branch_overlap("retry failed payment", min_score=0)
    assert ov["overlap_found"] and "feat/payment-retry by Alice [new]" in ov["summary"][0]

    st = tools.get_repo_structure("payments", "feat/payment-retry")
    assert {f["path"] for f in st["files"]} == {"billing.py", "Dockerfile", "retry.py"}
    assert tools.get_repo_structure("nope")["error"]

    rows = tools.run_cypher("MATCH (b:Branch) RETURN b.name AS name ORDER BY name")
    assert [r["name"] for r in rows["rows"]] == ["feat/payment-retry", "main"]
    nodes = tools.run_cypher("MATCH (s:Symbol {name:'charge'}) RETURN s")
    assert nodes["rows"][0]["s"]["name"] == "charge" and "embedding" not in nodes["rows"][0]["s"]
    assert "error" in tools.run_cypher("MATCH (n) DETACH DELETE n")
    assert tools.status()["Symbol"] == 3

    sync = tools.trigger_sync()
    assert sync["status"] == "ok" and sync["report"]["branches_unchanged"] == 2


@pytest.mark.parametrize("q", [
    "CREATE (n:X)", "match (n) set n.x = 1", "MATCH (n) DETACH DELETE n", "MERGE (n:X {id:1})",
    "DROP INDEX symbol_embedding", "MATCH (n) REMOVE n.x", "LOAD CSV FROM 'f' AS r RETURN r",
    "MATCH (n) CALL (n) { SET n.x = 1 } RETURN n",
])
def test_cypher_guard_rejects_writes(q):
    with pytest.raises(ValueError):
        assert_read_only_cypher(q)


def test_cypher_guard_allows_reads_with_keywords_in_strings():
    assert_read_only_cypher("MATCH (s:Symbol) WHERE s.name = 'create_user' RETURN s.name // DELETE")
    assert_read_only_cypher("MATCH (s:Symbol) WHERE s.description CONTAINS \"set up\" RETURN count(s)")


def test_mcp_server_registers_and_calls_tools(tools):
    server = build_server(tools)

    async def go():
        listed = await server.list_tools()
        names = {t.name for t in listed}
        assert {"discover_repos", "find_similar_implementations", "check_branch_overlap",
                "get_repo_structure", "trigger_sync", "run_cypher"} <= names
        result = await server.call_tool("check_branch_overlap", {"query": "retry failed payment", "min_score": 0})
        return result

    result = anyio.run(go)
    text = json.dumps(result, default=lambda o: getattr(o, "text", str(o)))
    assert "retry_payment" in text and "Alice" in text


def test_mcp_stdio_end_to_end(seeded):
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client

    params = StdioServerParameters(command=sys.executable,
                                   args=["-m", "org_code_graph.cli.main", "serve", "-c", str(seeded)])

    async def go():
        async with stdio_client(params) as (read, write):
            async with ClientSession(read, write) as session:
                await session.initialize()
                res = await session.call_tool("find_similar_implementations",
                                              {"query": "retry failed payment", "top_k": 2, "format": "json"})
                return json.loads(res.content[0].text)

    out = anyio.run(go)
    assert out["results"][0]["name"] == "retry_payment"


def test_viz_presets_and_custom_query(seeded, tmp_path):
    from org_code_graph.viz import PRESETS, write_view

    cfg = load_config(seeded)
    with open_app(cfg) as a:
        params = {"repo": "payments", "branch": None, "limit": 500,
                  "ids": [h["id"] for h in a.search("retry failed payment", top_k=2)]}
        with pytest.raises(ValueError):  # a single repo shares nothing with others
            write_view(a.db, tmp_path / "shared.html", preset="shared", params=params)
        with pytest.raises(ValueError):  # no HTTP endpoints in this fixture (covered in test_review.py)
            write_view(a.db, tmp_path / "contracts.html", preset="contracts", params=params)
        for name in set(PRESETS) - {"shared", "contracts"}:
            path, vg = write_view(a.db, tmp_path / f"{name}.html", preset=name, params=params)
            page = path.read_text()
            assert vg.nodes and "<title>" in page
            assert '"embedding"' not in page and "body_hash" not in page
        _, vg = write_view(a.db, tmp_path / "wip.html", preset="wip", params=params)
        captions = {n.caption for n in vg.nodes}
        assert "retry_payment" in captions and "retry.py" in captions and "feat/payment-retry (Alice)" in captions
        with pytest.raises(ValueError):
            write_view(a.db, tmp_path / "x.html", cypher="MATCH (n:Nope) RETURN n")


def test_cli_viz(seeded, tmp_path):
    out = tmp_path / "views" / "org.html"
    text = invoke("viz", "org", "-c", seeded, "--out", out, "--no-open")
    assert out.exists() and "nodes" in text
    invoke("viz", "search", "-c", seeded, "--text", "retry failed payment", "--min-score", "0",
           "--out", tmp_path / "s.html", "--no-open")
    invoke("viz", "-c", seeded, "-q", "MATCH (r:Repository)-[h:HAS_BRANCH]->(b) RETURN r, h, b",
           "--out", tmp_path / "q.html", "--no-open")
    assert runner.invoke(cli, ["viz", "-c", str(seeded), "-q", "MATCH (n) DELETE n", "--no-open"]).exit_code == 2
    assert runner.invoke(cli, ["viz", "repo", "-c", str(seeded), "--no-open"]).exit_code == 2
    assert runner.invoke(cli, ["viz", "nope", "-c", str(seeded), "--no-open"]).exit_code == 2
    assert "wip" in invoke("viz", "--list", "-c", seeded)


def test_doctor(seeded):
    out = invoke("doctor", "-c", seeded)
    assert "universal-ctags" in out and "database" in out


def test_local_source_with_org(tmp_path):
    from org_code_graph.config import SourceConfig
    from org_code_graph.sync.sources import resolve_source

    repos = resolve_source(SourceConfig(provider="local", org="acme", repos=[str(tmp_path / "svc")]))
    assert repos[0].full_name == "acme/svc" and repos[0].id == "local:acme/svc"
    assert repos[0].org.id == "local:acme"


def test_cli_overlap_skips_long_lived_branches(workspace):
    repo_path = load_config(workspace).sources[0].repos[0]
    repo = TempRepo.__new__(TempRepo)
    repo.path = __import__("pathlib").Path(repo_path)
    repo.checkout("stable", create=True)
    repo.commit({"retry.py": RETRY.replace("attempts=3", "attempts=4")}, "backport", author="Maint")
    repo.checkout("main")
    invoke("sync", "-c", workspace)
    q = ("overlap", "retry failed payment", "-c", workspace, "--min-score", "0", "--json")
    branches = {l["branch"] for h in json.loads(invoke(*q)) for l in h["locations"]}
    assert "stable" not in branches and "feat/payment-retry" in branches
    branches = {l["branch"] for h in json.loads(invoke(*q, "--all-branches")) for l in h["locations"]}
    assert "stable" in branches
    branches = {l["branch"] for h in json.loads(invoke(*q, "--ignore-branch", "feat/*")) for l in h["locations"]}
    assert not branches


def test_cli_viz_warns_when_truncated(seeded, tmp_path):
    result = runner.invoke(cli, ["viz", "repo", "--repo", "payments", "-c", str(seeded), "--limit", "1",
                                 "--out", str(tmp_path / "r.html"), "--no-open"])
    assert result.exit_code == 0 and "incomplete" in result.output

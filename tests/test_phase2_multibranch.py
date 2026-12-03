import pytest

from org_code_graph.db import queries
from org_code_graph.git import mirror
from org_code_graph.git.providers.base import local_repo
from org_code_graph.sync import indexer
from org_code_graph.sync.engine import SyncEngine, infer_topics
from tests.fixtures.gitrepo import TempRepo

BILLING = '''
class Billing:
    """Billing operations for customer accounts."""

    def charge(self, account_id, amount):
        """Charge an amount to a customer account."""
        return {"account": account_id, "amount": amount}
'''

UTILS = '''
def slugify(text):
    """Turn arbitrary text into a URL slug."""
    return text.lower().replace(" ", "-")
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
def repo(tmp_path):
    r = TempRepo(tmp_path / "src" / "payments")
    r.commit({"billing.py": BILLING, "utils.py": UTILS, "README.md": "# payments\n",
              "package-lock.json": "{}", "node_modules/x/index.js": "function x(){}",
              "Dockerfile": "FROM python:3.11\n"}, "init", author="Bob")
    r.checkout("feat/payment-retry", create=True)
    r.commit({"retry.py": RETRY}, "add retry", author="Alice")
    r.checkout("main")
    return r


@pytest.fixture
def parse_spy(monkeypatch):
    calls = []
    real = indexer.parse_files

    def spy(files, ctags=None):
        calls.extend(name for name, _ in files)
        return real(files, ctags=ctags)

    monkeypatch.setattr(indexer, "parse_files", spy)
    return calls


def test_mirror_plumbing(repo, tmp_path):
    path = mirror.ensure_mirror(repo.url, tmp_path / "cache" / "payments.git")
    branches = {b.name: b for b in mirror.list_branches(path)}
    assert set(branches) == {"main", "feat/payment-retry"}
    assert branches["main"].is_default and not branches["feat/payment-retry"].is_default
    assert branches["feat/payment-retry"].author == "Alice"
    entries = mirror.list_tree_blobs(path, branches["main"].commit_sha)
    paths = {e.path for e in entries}
    assert paths == {"billing.py", "utils.py", "README.md", "Dockerfile"}  # lock + node_modules filtered
    blob = next(e for e in entries if e.path == "utils.py")
    assert mirror.read_blob(path, blob.sha).decode() == UTILS
    assert mirror.read_blobs(path, [blob.sha, "0" * 40]) == {blob.sha: UTILS.encode()}


def test_multibranch_dedup_and_overlap(repo, tmp_path, db, embedder, parse_spy):
    engine = SyncEngine(db, embedder, tmp_path / "cache")
    report = engine.sync([local_repo(repo.url, "acme/payments")])
    assert not report.errors
    assert report.branches_updated == 2
    # unchanged files shared by both branches are parsed exactly once
    assert parse_spy.count("billing.py") == 1 and parse_spy.count("utils.py") == 1
    assert parse_spy.count("retry.py") == 1
    assert report.blobs_indexed == 5  # billing, utils, README, Dockerfile, retry

    shared = db.query("MATCH (b:Branch)-[:CONTAINS_FILE {path:'utils.py'}]->(f:FileBlob) "
                      "RETURN count(DISTINCT f) AS blobs, count(b) AS branches")[0]
    assert shared == {"blobs": 1, "branches": 2}
    assert db.query("MATCH (s:Symbol {name:'slugify'}) RETURN count(s) AS n")[0]["n"] == 1

    vec = embedder.embed_query("retry failed payment backoff")
    overlap = queries.check_branch_overlap(db, vec, top_k=5)
    assert overlap, "expected overlap on feature branch"
    top = overlap[0]
    assert top["name"] == "retry_payment"
    loc = top["locations"][0]
    assert loc["branch"] == "feat/payment-retry" and loc["author"] == "Alice"
    assert loc["status"] == "new" and loc["updated_at"]
    # symbols that also live on main are never reported as overlap
    names = {h["name"] for h in overlap}
    assert not names & {"slugify", "charge", "Billing"}

    main_only = queries.find_similar_implementations(db, vec, top_k=5, branches="main")
    assert "retry_payment" not in {h["name"] for h in main_only}
    all_br = queries.find_similar_implementations(db, vec, top_k=5)
    assert all_br[0]["name"] == "retry_payment"


def test_modified_symbol_is_reported_as_modified(repo, tmp_path, db, embedder):
    repo.checkout("feat/charge-currency", create=True)
    repo.commit({"billing.py": BILLING.replace("return {", "currency = 'USD'\n        return {")},
                "currency", author="Carol")
    repo.checkout("main")
    SyncEngine(db, embedder, tmp_path / "cache").sync([local_repo(repo.url, "acme/payments")])
    hits = queries.check_branch_overlap(db, embedder.embed_query("charge amount customer account"), top_k=10)
    charge = next(h for h in hits if h["name"] == "charge")
    assert charge["locations"][0]["branch"] == "feat/charge-currency"
    assert charge["locations"][0]["status"] == "modified"
    # Billing class body changed too, slugify did not
    assert "slugify" not in {h["name"] for h in hits}


def test_enrichment_languages_and_topics(repo, tmp_path, db, embedder):
    SyncEngine(db, embedder, tmp_path / "cache").sync([local_repo(repo.url, "acme/payments",
                                                                  topics=["Payments", "Billing"])])
    rows = queries.discover_repos(db, topic="payments")
    assert [r["full_name"] for r in rows] == ["acme/payments"]
    assert set(rows[0]["topics"]) >= {"payments", "billing", "docker"}
    assert rows[0]["languages"][0]["name"] == "Python"
    assert 0 < rows[0]["languages"][0]["percentage"] <= 100
    src = db.query("MATCH (:Repository)-[h:HAS_TOPIC]->(t:Topic {name:'docker'}) RETURN h.source AS s")
    assert src == [{"s": "inferred"}]
    assert queries.discover_repos(db, language="python")
    assert queries.discover_repos(db, language="rust") == []

    structure = queries.get_repo_structure(db, "acme/payments", "feat/payment-retry")
    paths = {f["path"]: f for f in structure["files"]}
    assert "retry.py" in paths
    assert [s["name"] for s in paths["billing.py"]["symbols"]] == ["Billing"]
    assert {b["name"] for b in structure["branches"]} == {"main", "feat/payment-retry"}
    assert queries.get_repo_structure(db, "acme/payments")["branch"] == "main"


def test_infer_topics():
    assert infer_topics(["package.json", "infra/main.tf", ".github/workflows/ci.yml", "a/b/c/d/go.mod"]) == \
        ["github-actions", "nodejs", "terraform"]

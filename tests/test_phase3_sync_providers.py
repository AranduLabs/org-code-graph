import threading
import time

import httpx
import pytest
import respx

from org_code_graph.config import load_config, parse_interval
from org_code_graph.db import queries
from org_code_graph.git.providers.base import local_repo
from org_code_graph.git.providers.github import GitHubProvider
from org_code_graph.git.providers.gitlab import GitLabProvider
from org_code_graph.sync import indexer
from org_code_graph.sync.engine import SyncEngine
from org_code_graph.sync.scheduler import PeriodicSync
from org_code_graph.sync.sources import resolve_source
from org_code_graph.config import SourceConfig
from tests.fixtures.gitrepo import TempRepo


def gh_repo(name, **kw):
    return {"name": name, "full_name": f"acme/{name}", "clone_url": f"https://github.com/acme/{name}.git",
            "html_url": f"https://github.com/acme/{name}", "default_branch": "main",
            "description": f"{name} service", "topics": ["Payments", "API"], "owner": {"login": "acme"},
            "archived": False, "fork": False, **kw}


@respx.mock
def test_github_pagination_languages_topics():
    api = "https://api.github.com"
    respx.get(f"{api}/orgs/acme/repos", params={"page": "2"}).mock(
        return_value=httpx.Response(200, json=[gh_repo("ledger", archived=True)]))
    respx.get(f"{api}/orgs/acme/repos").mock(return_value=httpx.Response(
        200, json=[gh_repo("payments"), gh_repo("web", fork=True)],
        headers={"Link": f'<{api}/orgs/acme/repos?per_page=100&type=all&page=2>; rel="next"'}))
    for name in ("payments", "web", "ledger"):
        respx.get(f"{api}/repos/acme/{name}/languages").mock(
            return_value=httpx.Response(200, json={"Python": 7500, "Shell": 2500}))

    provider = GitHubProvider(token="t0k")
    repos = provider.list_repos("acme")
    assert [r.full_name for r in repos] == ["acme/payments", "acme/web", "acme/ledger"]
    p = repos[0]
    assert p.id == "github:acme/payments" and p.org.id == "github:acme"
    assert p.topics == ["payments", "api"]
    assert p.languages == [{"name": "Python", "bytes": 7500, "percentage": 75.0},
                           {"name": "Shell", "bytes": 2500, "percentage": 25.0}]
    assert respx.calls[0].request.headers["Authorization"] == "Bearer t0k"

    kept = resolve_source(SourceConfig(provider="github", org="acme"), provider=provider)
    assert [r.name for r in kept] == ["payments"]  # fork + archived filtered
    kept = resolve_source(SourceConfig(provider="github", org="acme", include_forks=True, exclude=["pay*"]),
                          provider=provider)
    assert [r.name for r in kept] == ["web"]


def gl_project(pid, path, **kw):
    return {"id": pid, "name": path.title(), "path": path, "path_with_namespace": f"grp/sub/{path}",
            "http_url_to_repo": f"https://gitlab.com/grp/sub/{path}.git",
            "web_url": f"https://gitlab.com/grp/sub/{path}", "default_branch": "develop",
            "description": "desc", "topics": ["Billing"], "namespace": {"full_path": "grp/sub", "name": "Sub"},
            **kw}


@respx.mock
def test_gitlab_pagination_languages_topics():
    api = "https://gitlab.example.com/api/v4"
    route = respx.get(f"{api}/groups/grp%2Fsub/projects")
    route.side_effect = lambda req: (
        httpx.Response(200, json=[gl_project(1, "invoices")], headers={"x-next-page": "2"})
        if req.url.params["page"] == "1"
        else httpx.Response(200, json=[gl_project(2, "old", archived=True)], headers={"x-next-page": ""}))
    respx.get(f"{api}/projects/1/languages").mock(return_value=httpx.Response(200, json={"Go": 80.5, "Makefile": 19.5}))
    respx.get(f"{api}/projects/2/languages").mock(return_value=httpx.Response(200, json={}))

    provider = GitLabProvider(token="glpat", base_url="https://gitlab.example.com")
    repos = provider.list_repos("grp/sub")
    assert [r.full_name for r in repos] == ["grp/sub/invoices", "grp/sub/old"]
    inv = repos[0]
    assert inv.id == "gitlab:grp/sub/invoices" and inv.org.id == "gitlab:grp/sub"
    assert inv.languages == [{"name": "Go", "percentage": 80.5}, {"name": "Makefile", "percentage": 19.5}]
    assert inv.topics == ["billing"] and inv.default_branch == "develop"
    assert route.calls[0].request.headers["PRIVATE-TOKEN"] == "glpat"
    assert route.calls[1].request.url.params["page"] == "2"
    kept = resolve_source(SourceConfig(provider="gitlab", org="grp/sub"), provider=provider)
    assert [r.name for r in kept] == ["invoices"]


def test_provider_metadata_lands_in_graph(tmp_path, db, embedder):
    repo = TempRepo(tmp_path / "svc")
    repo.commit({"main.go": "package main\n\n// Run starts the server\nfunc Run() {}\n"})
    info = local_repo(repo.url, "grp/sub/svc", topics=["billing"],
                      languages=[{"name": "Go", "percentage": 80.5}, {"name": "Makefile", "percentage": 19.5}])
    SyncEngine(db, embedder, tmp_path / "cache").sync([info])
    rows = db.query("MATCH (:Repository {id:$r})-[u:USES_LANGUAGE]->(l) RETURN l.name AS n, u.percentage AS p "
                    "ORDER BY p DESC", {"r": info.id})
    assert rows == [{"n": "Go", "p": 80.5}, {"n": "Makefile", "p": 19.5}]
    assert db.query("MATCH (:Repository)-[h:HAS_TOPIC]->(:Topic {name:'billing'}) RETURN h.source AS s") == \
        [{"s": "provider"}]


def test_incremental_sync_and_pruning(tmp_path, db, embedder, monkeypatch):
    repo = TempRepo(tmp_path / "svc")
    repo.commit({"a.py": "def alpha():\n    '''Alpha.'''\n    return 1\n",
                 "b.py": "def beta():\n    return 2\n"}, author="Bob")
    repo.checkout("feat/old", create=True)
    repo.commit({"c.py": "def gamma():\n    return 3\n"}, author="Eve")
    repo.checkout("main")
    info = local_repo(repo.url, "acme/svc")
    engine = SyncEngine(db, embedder, tmp_path / "cache")
    first = engine.sync([info])
    assert first.branches_updated == 2 and first.blobs_indexed == 3

    # no-op resync: nothing re-indexed
    second = engine.sync([info])
    assert second.branches_updated == 0 and second.branches_unchanged == 2 and second.blobs_indexed == 0

    parsed = []
    real = indexer.parse_files
    monkeypatch.setattr(indexer, "parse_files", lambda files, ctags=None: (parsed.extend(n for n, _ in files),
                                                                            real(files, ctags=ctags))[1])
    repo.commit({"b.py": "def beta():\n    '''Beta v2.'''\n    return 22\n"}, author="Bob")
    repo.delete_branch("feat/old")
    third = engine.sync([info])
    assert parsed == ["b.py"]  # only the new blob
    assert third.blobs_indexed == 1 and third.branches_updated == 1 and third.branches_pruned == 1
    assert third.orphan_blobs_pruned == 2  # old b.py + c.py
    assert set(queries.get_branches(db, info.id)) == {"main"}
    names = {r["n"] for r in db.query("MATCH (s:Symbol) RETURN s.name AS n")}
    assert names == {"alpha", "beta"}
    assert db.query("MATCH (s:Symbol {name:'beta'}) RETURN s.description AS d") == [{"d": "Beta v2."}]
    assert db.query("MATCH (s:Symbol {name:'gamma'}) RETURN count(s) AS n")[0]["n"] == 0
    assert db.query("MATCH (r:Repository) RETURN r.last_synced_at IS NOT NULL AS ok") == [{"ok": True}]


def test_sync_continues_after_repo_error(tmp_path, db, embedder):
    good = TempRepo(tmp_path / "good")
    good.commit({"x.py": "def x():\n    pass\n"})
    bad = local_repo(str(tmp_path / "does-not-exist"), "acme/bad")
    report = SyncEngine(db, embedder, tmp_path / "cache").sync([bad, local_repo(good.url, "acme/good")])
    assert len(report.errors) == 1 and "acme/bad" in report.errors[0]
    assert report.branches_updated == 1


def test_scheduler_survives_errors_and_runs_periodically():
    calls = []

    def job():
        calls.append(time.time())
        if len(calls) == 1:
            raise httpx.ConnectError("network down")
        return len(calls)

    errors = []
    sched = PeriodicSync(job, interval_s=1, on_error=errors.append).start()
    deadline = time.time() + 5
    while len(calls) < 2 and time.time() < deadline:
        time.sleep(0.05)
    sched.trigger()
    while len(calls) < 3 and time.time() < deadline:
        time.sleep(0.05)
    sched.stop()
    assert len(calls) >= 3 and len(errors) == 1
    assert sched.failures == 1 and sched.last_result >= 2 and not sched.running


def test_config_loading(tmp_path, monkeypatch):
    cfg_file = tmp_path / "org-code-graph.yaml"
    cfg_file.write_text("""
database: {path: data/graph}
sync: {interval_minutes: 30m}
sources:
  - provider: github
    org: acme
    token_env: MY_GH
  - provider: gitlab
    group: grp/sub
    base_url: https://gitlab.example.com
  - provider: local
    repos: [../repo-a]
""")
    monkeypatch.setenv("MY_GH", "secret")
    cfg = load_config(cfg_file)
    assert cfg.db_path == str(tmp_path / "data/graph")
    assert cfg.sync_interval_minutes == 30
    gh, gl, local = cfg.sources
    assert gh.token == "secret" and gl.org == "grp/sub" and gl.base_url == "https://gitlab.example.com"
    assert local.repos == [str(tmp_path / "../repo-a")]
    assert parse_interval("1h") == 60 and parse_interval("90s") == 1.5
    with pytest.raises(ValueError):
        parse_interval("soon")


def test_overlap_ignores_long_lived_branches(tmp_path, db, embedder):
    from org_code_graph.db.queries import branch_globs_to_regex

    assert branch_globs_to_regex(["stable", "*-maintenance", "release/*", "v1.?"]) == \
        ["^stable$", "^.*\\-maintenance$", "^release/.*$", "^v1\\..$"]

    repo = TempRepo(tmp_path / "lib")
    repo.commit({"core.py": "def parse_args(argv):\n    '''Parse command line arguments.'''\n    return argv\n"})
    for branch, author in [("stable", "Maint"), ("0.6-maintenance", "Maint"), ("feat/new-parser", "Ann")]:
        repo.checkout(branch, create=True)
        repo.commit({"core.py": "def parse_args(argv):\n    '''Parse command line arguments.'''\n"
                                f"    return list(argv)  # {branch}\n"}, author=author)
        repo.checkout("main")
    SyncEngine(db, embedder, tmp_path / "cache").sync([local_repo(repo.url, "acme/lib")])
    vec = embedder.embed_query("parse command line arguments")

    every = queries.check_branch_overlap(db, vec, top_k=5)
    assert {l["branch"] for h in every for l in h["locations"]} == {"stable", "0.6-maintenance", "feat/new-parser"}
    from org_code_graph.config import DEFAULT_IGNORE_BRANCHES
    wip = queries.check_branch_overlap(db, vec, top_k=5, ignore_branches=DEFAULT_IGNORE_BRANCHES)
    assert {l["branch"] for h in wip for l in h["locations"]} == {"feat/new-parser"}


def test_overlap_ignore_config(tmp_path):
    from org_code_graph.config import DEFAULT_IGNORE_BRANCHES

    cfg_file = tmp_path / "c.yaml"
    cfg_file.write_text("sources: []\n")
    assert load_config(cfg_file).overlap_ignore_branches == list(DEFAULT_IGNORE_BRANCHES)
    cfg_file.write_text("overlap: {ignore_branches: ['legacy/*']}\n")
    assert load_config(cfg_file).overlap_ignore_branches == ["legacy/*"]
    cfg_file.write_text("overlap: {ignore_branches: []}\n")
    assert load_config(cfg_file).overlap_ignore_branches == []

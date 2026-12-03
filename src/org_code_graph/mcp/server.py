"""MCP stdio server exposing org-code-graph to coding agents."""

from __future__ import annotations

import datetime as dt
import json
import logging
import threading
from typing import Any

import anyio

from org_code_graph.app import App, run_read_only_cypher
from org_code_graph.db import queries
from org_code_graph.sync.scheduler import PeriodicSync

log = logging.getLogger(__name__)

INSTRUCTIONS = """\
org-code-graph indexes every active branch of the organization's repositories (functions, classes,
methods with signatures and docstrings, plus vector embeddings).
Before writing new code: call `find_similar_implementations` to reuse existing code, and
`check_branch_overlap` to see if a colleague is already building the same thing on another branch.
Use `discover_repos` / `get_repo_structure` to orient yourself in unfamiliar repositories."""


def to_jsonable(value: Any) -> Any:
    if isinstance(value, dict):
        return {k: to_jsonable(v) for k, v in value.items() if k != "embedding"}
    if isinstance(value, (list, tuple)):
        return [to_jsonable(v) for v in value]
    if isinstance(value, (dt.datetime, dt.date, dt.time)):
        return value.isoformat()
    if hasattr(value, "labels") and hasattr(value, "properties"):  # Node
        return {"labels": list(value.labels), **to_jsonable(dict(value.properties))}
    if hasattr(value, "type") and hasattr(value, "properties"):  # Relationship
        return {"type": value.type, **to_jsonable(dict(value.properties))}
    if isinstance(value, (str, int, float, bool)) or value is None:
        return value
    return str(value)


class OrgCodeGraphTools:
    """Tool handlers (sync; the MCP layer runs them in worker threads)."""

    def __init__(self, app: App, scheduler: PeriodicSync | None = None):
        self.app = app
        self.scheduler = scheduler
        self._sync_lock = threading.Lock()

    def discover_repos(self, language: str | None = None, topic: str | None = None) -> dict:
        repos = queries.discover_repos(self.app.db, language=language, topic=topic)
        return {"count": len(repos), "repositories": to_jsonable(repos)}

    def find_similar_implementations(self, query: str, top_k: int = 10, repo: str | None = None,
                                     language: str | None = None, topic: str | None = None,
                                     include_feature_branches: bool = True) -> dict:
        hits = self.app.search(query, top_k=top_k, repo=repo, language=language, topic=topic,
                               branches="all" if include_feature_branches else "main")
        return {"query": query, "count": len(hits), "results": to_jsonable(hits)}

    def check_branch_overlap(self, query: str, repo: str | None = None, language: str | None = None,
                             topic: str | None = None, top_k: int = 10, min_score: float = 0.8,
                             include_long_lived_branches: bool = False) -> dict:
        hits = self.app.overlap(query, top_k=top_k, repo=repo, language=language, topic=topic,
                                min_score=min_score, ignore_branches=[] if include_long_lived_branches else None)
        summary = [
            f"{h['qualified_name']} ({h['kind']}) in {h['repo']} on "
            + ", ".join(f"{l['branch']} by {l.get('author') or '?'} [{l.get('status')}]" for l in h["locations"])
            + f" — score {h['score']}"
            for h in hits
        ]
        return {"query": query, "overlap_found": bool(hits), "summary": summary, "results": to_jsonable(hits)}

    def get_repo_structure(self, repo: str, branch: str | None = None, max_files: int = 300) -> dict:
        out = queries.get_repo_structure(self.app.db, repo, branch, max_files=max_files)
        if out is None:
            return {"error": f"repository not found: {repo}"}
        return to_jsonable(out)

    def trigger_sync(self, repo: str | None = None) -> dict:
        if self.app.engine is None:
            return {"error": "server opened the database read-only (another process holds it); sync disabled"}
        if not self._sync_lock.acquire(blocking=False):
            return {"status": "busy", "message": "a sync triggered via MCP is already running"}
        try:
            report = self.app.sync(only=repo)
        finally:
            self._sync_lock.release()
        return {"status": "ok", "report": to_jsonable(report.as_dict())}

    def run_cypher(self, query: str, params: dict | None = None) -> dict:
        try:
            rows = run_read_only_cypher(self.app.db, query, params)
        except ValueError as e:
            return {"error": str(e)}
        return {"rows": to_jsonable(rows), "count": len(rows)}

    def status(self) -> dict:
        out = to_jsonable(queries.stats(self.app.db))
        out["read_only"] = self.app.read_only
        if self.scheduler:
            out["scheduler"] = {"runs": self.scheduler.runs, "failures": self.scheduler.failures,
                                "interval_minutes": round(self.scheduler.interval_s / 60, 2)}
        return out


def build_server(tools: OrgCodeGraphTools):
    from mcp.server.mcpserver import MCPServer

    server = MCPServer(name="org-code-graph", instructions=INSTRUCTIONS)

    async def _run(fn, *args, **kwargs) -> str:
        result = await anyio.to_thread.run_sync(lambda: fn(*args, **kwargs))
        return json.dumps(result, indent=1, default=str)

    @server.tool(description="List indexed repositories, optionally filtered by programming language "
                             "and/or topic (e.g. language='Python', topic='payments').")
    async def discover_repos(language: str | None = None, topic: str | None = None) -> str:
        return await _run(tools.discover_repos, language=language, topic=topic)

    @server.tool(description="Semantic search for existing functions/classes/methods across all repos "
                             "and branches. Use before implementing something new to find code to reuse. "
                             "`query` is natural language or a signature. Results include repo, branches, "
                             "file paths, signature and docstring.")
    async def find_similar_implementations(query: str, top_k: int = 10, repo: str | None = None,
                                           language: str | None = None, topic: str | None = None,
                                           include_feature_branches: bool = True) -> str:
        return await _run(tools.find_similar_implementations, query, top_k=top_k, repo=repo,
                          language=language, topic=topic, include_feature_branches=include_feature_branches)

    @server.tool(description="Detect work in progress on OTHER branches that overlaps with what you are about "
                             "to build: returns symbols that are new or modified on non-default branches "
                             "(not on the default branch), with branch name, author, last update and score. "
                             "Long-lived branches (stable, *-maintenance, release/*) are skipped unless "
                             "include_long_lived_branches=true.")
    async def check_branch_overlap(query: str, repo: str | None = None, language: str | None = None,
                                   topic: str | None = None, top_k: int = 10, min_score: float = 0.8,
                                   include_long_lived_branches: bool = False) -> str:
        return await _run(tools.check_branch_overlap, query, repo=repo, language=language, topic=topic,
                          top_k=top_k, min_score=min_score, include_long_lived_branches=include_long_lived_branches)

    @server.tool(description="Files and top-level symbols of a repository branch (default branch if omitted), "
                             "plus the list of active branches with authors.")
    async def get_repo_structure(repo: str, branch: str | None = None, max_files: int = 300) -> str:
        return await _run(tools.get_repo_structure, repo, branch=branch, max_files=max_files)

    @server.tool(description="Run an incremental sync now (all configured repos, or one repo by name).")
    async def trigger_sync(repo: str | None = None) -> str:
        return await _run(tools.trigger_sync, repo=repo)

    @server.tool(description="Run a READ-ONLY Cypher query (Relate dialect) against the code graph. Labels: "
                             "Organization, Repository, Branch, FileBlob, Symbol, ProgrammingLanguage, Topic. "
                             "Rels: OWNS, HAS_BRANCH, CONTAINS_FILE{path}, DEFINES, CHILD_OF, USES_LANGUAGE, "
                             "WRITTEN_IN, HAS_TOPIC. Write clauses are rejected; max 200 rows.")
    async def run_cypher(query: str, params: dict | None = None) -> str:
        return await _run(tools.run_cypher, query, params)

    @server.tool(description="Index statistics: counts of repos, branches, blobs, symbols and last sync time.")
    async def status() -> str:
        return await _run(tools.status)

    return server


def serve(app: App, sync_interval_minutes: float | None = None) -> None:
    scheduler = None
    if sync_interval_minutes and app.engine is not None:
        scheduler = PeriodicSync(lambda: app.sync(), interval_s=sync_interval_minutes * 60,
                                 on_result=lambda r: log.info("periodic sync: %s", r)).start()
    tools = OrgCodeGraphTools(app, scheduler)
    try:
        build_server(tools).run("stdio")
    finally:
        if scheduler:
            scheduler.stop()

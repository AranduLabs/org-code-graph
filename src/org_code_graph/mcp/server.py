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
org-code-graph indexes every active branch of the organization's repositories: functions, classes and methods
with signatures, docstrings, body-aware embeddings, the names each one calls and the HTTP endpoints each one
exposes or calls. Token-cheap workflow:
1. Before implementing: `find_similar_implementations` (reuse what exists), then `check_branch_overlap`
   (is a colleague already building it on another branch?). Describe the feature in one line.
2. To understand code: `get_symbol_source` on the result `id`s, then `trace_calls` on the same id to see what it
   uses (callees) and who uses it (callers). Read more source only for the nodes that matter (their `id`s are in
   the tree). Read single symbols, not whole files. Across services: `trace_endpoint` (who exposes a route, who
   calls it from other repos).
3. Before committing or reviewing a large diff: `review_changes(path=<working tree>)` (uncommitted work too) or
   `review_changes(repo, branch)`: changed symbols instead of changed lines, callers outside the diff that break
   or need checking, added code that duplicates existing code, overlap with other branches, endpoint consumers.
   Read only the symbols it flags. To pay down duplication: `find_consolidation_candidates`.
4. To orient: `discover_repos` -> `get_repo_structure` with `path_prefix` and detail="outline" ("files" is
   cheaper, "full" adds methods) -> `run_cypher` (read-only) for aggregates. Schema:
   (:Repository {full_name})-[:HAS_BRANCH]->(:Branch {name,is_default,author})-[:CONTAINS_FILE {path}]->
   (:FileBlob {sha,language})-[:DEFINES]->(:Symbol {id,name,qualified_name,kind,signature,start_line,end_line,calls,
   loc,shape_hash})-[:EXPOSES|CONSUMES]->(:Endpoint {key,method,path}).
   Example (classes per file): MATCH (:Repository {full_name:'org/x'})-[:HAS_BRANCH]->(:Branch {is_default:true})
   -[c:CONTAINS_FILE]->(:FileBlob)-[:DEFINES]->(s:Symbol {kind:'class'})
   RETURN c.path AS path, count(s) AS classes ORDER BY classes DESC LIMIT 20
Output is terse text grouped by repo/file, with full `id=` values to pass to other tools; `format="json"` gives
structured data. Calls are resolved by name: `ambiguous` marks names defined several times, `external` lists
names not defined on the branch (stdlib, third party)."""

MAX_LOCATIONS = 5
MAX_DESCRIPTION = 200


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


def prune(value: Any) -> Any:
    """Drop None / "" / [] / {} recursively (False and 0 are kept)."""
    if isinstance(value, dict):
        out = {k: prune(v) for k, v in value.items()}
        return {k: v for k, v in out.items() if v is not None and v != "" and v != [] and v != {}}
    if isinstance(value, list):
        return [prune(v) for v in value]
    return value


def dumps(value: Any) -> str:
    """Compact JSON for tool results (no indentation, empty fields dropped)."""
    return json.dumps(prune(to_jsonable(value)), separators=(",", ":"), default=str, ensure_ascii=False)


def _truncate(text: str | None, limit: int = MAX_DESCRIPTION) -> str | None:
    if text and len(text) > limit:
        return text[: limit - 1].rstrip() + "…"
    return text


def compact_hits(hits: list[dict], max_locations: int = MAX_LOCATIONS) -> list[dict]:
    """Token-lean search/overlap hits: short descriptions, capped locations, no commit SHAs,
    author/date only for non-default branches."""
    out = []
    for h in hits:
        c = {k: v for k, v in h.items() if k not in {"locations", "scope", "description"}}
        if h.get("name") == h.get("qualified_name"):
            c.pop("qualified_name", None)
        c["description"] = _truncate(h.get("description"))
        locs = []
        for loc in h["locations"][:max_locations]:
            l = {"branch": loc["branch"], "path": loc["path"]}
            if loc.get("is_default"):
                l["default"] = True
            else:
                l["author"] = loc.get("author")
                l["updated"] = str(loc.get("updated_at") or "")[:10]
            for k in ("status", "start_line"):
                if k in loc:
                    l[k] = loc[k]
            locs.append(l)
        c["locations"] = locs
        if len(h["locations"]) > max_locations:
            c["more_locations"] = len(h["locations"]) - max_locations
        out.append(c)
    return out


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
        return {"query": query, "count": len(hits), "results": to_jsonable(compact_hits(hits))}

    def check_branch_overlap(self, query: str, repo: str | None = None, language: str | None = None,
                             topic: str | None = None, top_k: int = 10, min_score: float = 0.8,
                             include_long_lived_branches: bool = False) -> dict:
        hits = self.app.overlap(query, top_k=top_k, repo=repo, language=language, topic=topic,
                                min_score=min_score, ignore_branches=[] if include_long_lived_branches else None)
        summary = [
            f"{h['qualified_name']} ({h['kind']}) in {h['repo']} on "
            + ", ".join(f"{l['branch']} by {l.get('author') or '?'} [{l.get('status')}]"
                        for l in h["locations"][:MAX_LOCATIONS])
            + (f" +{len(h['locations']) - MAX_LOCATIONS} more" if len(h["locations"]) > MAX_LOCATIONS else "")
            + f" — score {h['score']}"
            for h in hits
        ]
        return {"query": query, "overlap_found": bool(hits), "summary": summary,
                "results": to_jsonable(compact_hits(hits))}

    def get_symbol_source(self, id: str | None = None, repo: str | None = None, path: str | None = None,
                          name: str | None = None, branch: str | None = None, context: int = 0,
                          max_lines: int = 200) -> dict:
        return to_jsonable(self.app.symbol_source(id, repo=repo, path=path, name=name, branch=branch,
                                                  context=context, max_lines=max_lines))

    def get_repo_structure(self, repo: str, branch: str | None = None, path_prefix: str | None = None,
                           detail: str = "outline", include_tests: bool = False, max_files: int = 300) -> dict:
        try:
            out = queries.get_repo_structure(self.app.db, repo, branch, max_files=max_files, path_prefix=path_prefix,
                                             include_tests=include_tests, detail=detail)
        except ValueError as e:
            return {"error": str(e)}
        if out is None:
            return {"error": f"repository not found: {repo}"}
        for b in out["branches"]:  # keep the list short: name, default flag, author, date
            b.pop("commit_sha", None)
            b["updated_at"] = str(b.get("updated_at") or "")[:10]
        return to_jsonable(out)

    def trace_calls(self, id: str | None = None, repo: str | None = None, path: str | None = None,
                    name: str | None = None, branch: str | None = None, direction: str = "callees",
                    depth: int = 1, max_nodes: int = 60) -> dict:
        return to_jsonable(self.app.trace_calls(id, repo=repo, path=path, name=name, branch=branch,
                                                direction=direction, depth=depth, max_nodes=max_nodes))

    def review_changes(self, repo: str | None = None, branch: str | None = None, path: str | None = None,
                       base: str | None = None, duplicate_min_score: float = 0.92, overlap_min_score: float = 0.92,
                       include_tests: bool = True, max_symbols: int = 200) -> dict:
        return to_jsonable(self.app.review_changes(repo=repo, branch=branch, path=path, base=base,
                                                   duplicate_min_score=duplicate_min_score,
                                                   overlap_min_score=overlap_min_score,
                                                   include_tests=include_tests, max_symbols=max_symbols))

    def find_consolidation_candidates(self, repo: str | None = None, min_score: float = 0.93, min_lines: int = 6,
                                      kinds: list[str] | None = None, cross_repo_only: bool = False,
                                      include_tests: bool = False, limit: int = 20) -> dict:
        return to_jsonable(self.app.consolidation_candidates(repo=repo, min_score=min_score, min_lines=min_lines,
                                                             kinds=kinds, cross_repo_only=cross_repo_only,
                                                             include_tests=include_tests, limit=limit))

    def trace_endpoint(self, query: str | None = None, method: str | None = None, repo: str | None = None,
                       all_branches: bool = False, unmatched: bool = False, limit: int = 50) -> dict:
        return to_jsonable(self.app.endpoints(query=query, method=method, repo=repo, all_branches=all_branches,
                                              unmatched=unmatched, limit=limit))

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
        out["index_version"] = self.app.index_version
        if self.app.warnings:
            out["warnings"] = list(self.app.warnings)
        if self.scheduler:
            out["scheduler"] = {"runs": self.scheduler.runs, "failures": self.scheduler.failures,
                                "interval_minutes": round(self.scheduler.interval_s / 60, 2)}
        return out


FORMAT_DOC = " `format`: 'text' (default, terse) or 'json'."


def format_result(tool: str, result: Any, format: str = "text") -> str:
    """Tool output: terse text (``render``) or compact JSON."""
    from org_code_graph.mcp.render import render

    return dumps(result) if format == "json" else render(tool, result)


def build_server(tools: OrgCodeGraphTools):
    from mcp.server.mcpserver import MCPServer

    server = MCPServer(name="org-code-graph", instructions=INSTRUCTIONS)

    async def _run(tool: str, format: str, fn, *args, **kwargs) -> str:
        result = await anyio.to_thread.run_sync(lambda: fn(*args, **kwargs))
        return format_result(tool, result, format)

    @server.tool(description="Orient: list indexed repositories (default branch, branch count, languages, "
                             "topics), optionally filtered by language and/or topic (e.g. language='Python', "
                             "topic='payments'). Next: get_repo_structure." + FORMAT_DOC)
    async def discover_repos(language: str | None = None, topic: str | None = None, format: str = "text") -> str:
        return await _run("discover_repos", format, tools.discover_repos, language=language, topic=topic)

    @server.tool(description="Semantic search for existing functions/classes/methods across all repos and "
                             "branches. Call it FIRST before implementing (reuse instead of duplicating) and to "
                             "locate code you need to understand. `query` is natural language or a signature. "
                             "One result per symbol: score, signature, path:lines, branches, id, short docstring. "
                             "Next: get_symbol_source(id) / trace_calls(id)." + FORMAT_DOC)
    async def find_similar_implementations(query: str, top_k: int = 10, repo: str | None = None,
                                           language: str | None = None, topic: str | None = None,
                                           include_feature_branches: bool = True, format: str = "text") -> str:
        return await _run("find_similar_implementations", format, tools.find_similar_implementations, query,
                          top_k=top_k, repo=repo, language=language, topic=topic,
                          include_feature_branches=include_feature_branches)

    @server.tool(description="Call before implementing, after find_similar_implementations. Detects work in "
                             "progress on OTHER branches that overlaps with what you are about to build: symbols "
                             "new or modified on non-default branches, with branch, author, last update and score. "
                             "Long-lived branches (stable, *-maintenance, release/*) are skipped unless "
                             "include_long_lived_branches=true." + FORMAT_DOC)
    async def check_branch_overlap(query: str, repo: str | None = None, language: str | None = None,
                                   topic: str | None = None, top_k: int = 10, min_score: float = 0.8,
                                   include_long_lived_branches: bool = False, format: str = "text") -> str:
        return await _run("check_branch_overlap", format, tools.check_branch_overlap, query, repo=repo,
                          language=language, topic=topic, top_k=top_k, min_score=min_score,
                          include_long_lived_branches=include_long_lived_branches)

    @server.tool(description="Source code of ONE symbol (function/class/method), not the whole file: pass `id` "
                             "(from any other tool) or `repo` + `path` + `name` (qualified, e.g. 'Flask.route'; "
                             "optional `branch`). `context` adds lines around it; capped at `max_lines`. Text "
                             "output: one header line, then numbered lines. Next: trace_calls(id)." + FORMAT_DOC)
    async def get_symbol_source(id: str | None = None, repo: str | None = None, path: str | None = None,
                                name: str | None = None, branch: str | None = None, context: int = 0,
                                max_lines: int = 200, format: str = "text") -> str:
        return await _run("get_symbol_source", format, tools.get_symbol_source, id, repo=repo, path=path,
                          name=name, branch=branch, context=context, max_lines=max_lines)

    @server.tool(description="Who calls what: the call tree of one symbol on one branch (default branch unless "
                             "`branch`). Pass `id` or `repo` + `path` + `name`. `direction`: 'callees' (what it "
                             "uses, default), 'callers' (who uses it) or 'both'; `depth` 1-3 hops; at most "
                             "`max_nodes` nodes expanded. Resolved by name: same-file definitions win; "
                             "'ambiguous' = the name is defined several times on the branch; 'external' = not "
                             "defined on the branch (stdlib/third party). Every node has an id for "
                             "get_symbol_source." + FORMAT_DOC)
    async def trace_calls(id: str | None = None, repo: str | None = None, path: str | None = None,
                          name: str | None = None, branch: str | None = None, direction: str = "callees",
                          depth: int = 1, max_nodes: int = 60, format: str = "text") -> str:
        return await _run("trace_calls", format, tools.trace_calls, id, repo=repo, path=path, name=name,
                          branch=branch, direction=direction, depth=depth, max_nodes=max_nodes)

    @server.tool(description="Orient in a repository branch (default branch if omitted): files and symbols plus "
                             "active branches with authors. Narrow it with `path_prefix` (e.g. 'src/flask/'). "
                             "`detail`: 'files' (paths, language, symbol count: cheapest), 'outline' (default: "
                             "top-level classes/functions with signatures), 'full' (methods indented under "
                             "classes). Tests are skipped unless include_tests=true." + FORMAT_DOC)
    async def get_repo_structure(repo: str, branch: str | None = None, path_prefix: str | None = None,
                                 detail: str = "outline", include_tests: bool = False, max_files: int = 300,
                                 format: str = "text") -> str:
        return await _run("get_repo_structure", format, tools.get_repo_structure, repo, branch=branch,
                          path_prefix=path_prefix, detail=detail, include_tests=include_tests, max_files=max_files)

    @server.tool(description="Review a change by SYMBOL instead of by line, before committing or when a diff is "
                             "too large to read. Either `path` = a local git working tree (compares it, including "
                             "uncommitted and untracked files, with the merge-base of `base`, default the default "
                             "branch; `repo` optional) or `repo` + `branch` (an indexed branch, vs. its merge-base). "
                             "Returns: added/modified/removed/moved symbols with signature changes; impact = callers "
                             "on the default branch outside the diff (removed-but-still-called = probable break); "
                             "duplicates = added code that already exists on a default branch (clone or similar, "
                             "score >= duplicate_min_score); overlap = similar work on other branches; contracts = "
                             "HTTP endpoints changed and their consumers in other repos, called endpoints nobody "
                             "exposes. Every symbol has an id for get_symbol_source/trace_calls." + FORMAT_DOC)
    async def review_changes(repo: str | None = None, branch: str | None = None, path: str | None = None,
                             base: str | None = None, duplicate_min_score: float = 0.92,
                             overlap_min_score: float = 0.92, include_tests: bool = True, max_symbols: int = 200,
                             format: str = "text") -> str:
        return await _run("review_changes", format, tools.review_changes, repo=repo, branch=branch, path=path,
                          base=base, duplicate_min_score=duplicate_min_score, overlap_min_score=overlap_min_score,
                          include_tests=include_tests, max_symbols=max_symbols)

    @server.tool(description="Find duplicated code worth consolidating, across the default branches: clusters of "
                             "exact copies, clones (same structure, renamed identifiers/literals) and semantically "
                             "similar functions (score >= min_score, 0.93 default). Each cluster lists members with "
                             "repo/path/lines/id and a suggestion (shared package when it spans repos, internal "
                             "helper otherwise). `repo` keeps clusters touching that repo; `cross_repo_only`; "
                             "`min_lines` (6) skips trivial code; `kinds` default ['function','method']." + FORMAT_DOC)
    async def find_consolidation_candidates(repo: str | None = None, min_score: float = 0.93, min_lines: int = 6,
                                            kinds: list[str] | None = None, cross_repo_only: bool = False,
                                            include_tests: bool = False, limit: int = 20,
                                            format: str = "text") -> str:
        return await _run("find_consolidation_candidates", format, tools.find_consolidation_candidates, repo=repo,
                          min_score=min_score, min_lines=min_lines, kinds=kinds, cross_repo_only=cross_repo_only,
                          include_tests=include_tests, limit=limit)

    @server.tool(description="HTTP contracts across repositories: which symbol exposes a route (FastAPI/Flask, "
                             "Express/Nest, Spring, ASP.NET, gin/chi...) and which symbols call it (fetch, axios, "
                             "generated API clients, HttpClient, requests...), e.g. the front-end hooks that call a "
                             "backend controller. `query`: a path ('/api/courses/{id}') or fragment ('courses'); "
                             "`method`; `repo`; `unmatched=true` lists client calls no indexed service exposes. "
                             "Default branches only unless all_branches=true." + FORMAT_DOC)
    async def trace_endpoint(query: str | None = None, method: str | None = None, repo: str | None = None,
                             all_branches: bool = False, unmatched: bool = False, limit: int = 50,
                             format: str = "text") -> str:
        return await _run("trace_endpoint", format, tools.trace_endpoint, query=query, method=method, repo=repo,
                          all_branches=all_branches, unmatched=unmatched, limit=limit)

    @server.tool(description="Run an incremental sync now (all configured repos, or one repo by name)." + FORMAT_DOC)
    async def trigger_sync(repo: str | None = None, format: str = "text") -> str:
        return await _run("trigger_sync", format, tools.trigger_sync, repo=repo)

    @server.tool(description="Run a READ-ONLY Cypher query (Relate dialect) for aggregate questions (counts, "
                             "lists across repos/branches). Labels: Organization, Repository{full_name}, "
                             "Branch{name,is_default,author,updated_at}, FileBlob{sha,language}, Symbol{id,name,"
                             "qualified_name,kind,signature,start_line,end_line,calls (callee names)}, "
                             "ProgrammingLanguage, Topic, Endpoint{key,method,path}. Rels: OWNS, HAS_BRANCH, "
                             "CONTAINS_FILE{path}, DEFINES, CHILD_OF (method->class), USES_LANGUAGE, WRITTEN_IN, "
                             "HAS_TOPIC, EXPOSES / CONSUMES (Symbol->Endpoint). Return properties, "
                             "not whole nodes. Write clauses are rejected; max 200 rows. Text output: "
                             "tab-separated rows." + FORMAT_DOC)
    async def run_cypher(query: str, params: dict | None = None, format: str = "text") -> str:
        return await _run("run_cypher", format, tools.run_cypher, query, params)

    @server.tool(description="Index statistics: counts of repos, branches, blobs, symbols, last sync time, index "
                             "version and warnings." + FORMAT_DOC)
    async def status(format: str = "text") -> str:
        return await _run("status", format, tools.status)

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

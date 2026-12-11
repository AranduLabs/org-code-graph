"""Shared wiring for CLI and MCP server."""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from org_code_graph.config import Config, SourceConfig
from org_code_graph.db import queries
from org_code_graph.db.client import GraphDB, open_db
from org_code_graph.db.schema import ensure_schema
from org_code_graph.git import mirror
from org_code_graph.git.providers.base import RepoInfo
from org_code_graph.parsing.embeddings import Embedder, FastEmbedder, HashEmbedder
from org_code_graph.sync.engine import SyncEngine, SyncReport
from org_code_graph.sync.indexer import INDEX_VERSION
from org_code_graph.sync.sources import resolve_repos, resolve_source

log = logging.getLogger(__name__)


def make_embedder(cfg: Config) -> Embedder:
    if cfg.embedding_backend == "hash":
        return HashEmbedder()
    return FastEmbedder(cfg.embedding_model, cache_dir=f"{cfg.cache_dir}/models")


@dataclass
class App:
    cfg: Config
    db: GraphDB
    embedder: Embedder
    engine: SyncEngine | None = None
    warnings: list[str] = field(default_factory=list)
    index_version: int = INDEX_VERSION

    @property
    def index_outdated(self) -> bool:
        return self.index_version < INDEX_VERSION

    @property
    def read_only(self) -> bool:
        return self.db.read_only

    def close(self) -> None:
        self.db.close()

    def __enter__(self) -> "App":
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    # -- sync ------------------------------------------------------------------
    def sync(self, only: str | None = None, sources: list[SourceConfig] | None = None,
             repos: list[RepoInfo] | None = None, reindex: bool = False) -> SyncReport:
        """Incremental sync; ``reindex`` re-parses every referenced blob with the current parser."""
        if self.engine is None:
            raise RuntimeError("database is open read-only (another process holds the writer); sync unavailable")
        if repos is None:
            if sources is not None:
                repos = [r for s in sources for r in resolve_source(s)]
                if only:
                    repos = [r for r in repos if only in (r.id, r.name, r.full_name)]
            else:
                repos = resolve_repos(self.cfg, only=only)
        full = only is None and sources is None
        report = self.engine.sync(repos, prune_missing_repos=self.cfg.prune_missing_repos and full, reindex=reindex)
        if reindex and full and not report.errors:
            queries.set_index_version(self.db, INDEX_VERSION)
            self.index_version = INDEX_VERSION
            self.warnings = [w for w in self.warnings if "--reindex" not in w]
        return report

    # -- queries -----------------------------------------------------------------
    def search(self, query: str, top_k: int = 10, repo: str | None = None, language: str | None = None,
               topic: str | None = None, branches: str = "all") -> list[dict[str, Any]]:
        vec = self.embedder.embed_query(query)
        return queries.find_similar_implementations(self.db, vec, top_k=top_k, repo=repo, language=language,
                                                    topic=topic, branches=branches)

    def overlap(self, query: str, top_k: int = 10, repo: str | None = None, language: str | None = None,
                topic: str | None = None, min_score: float = 0.0,
                ignore_branches: list[str] | None = None) -> list[dict[str, Any]]:
        """``ignore_branches=None`` uses the config's ``overlap.ignore_branches``; ``[]`` considers every branch."""
        vec = self.embedder.embed_query(query)
        ignore = self.cfg.overlap_ignore_branches if ignore_branches is None else ignore_branches
        return queries.check_branch_overlap(self.db, vec, top_k=top_k, repo=repo, language=language,
                                            topic=topic, min_score=min_score, ignore_branches=ignore)

    def mirror_path(self, provider: str, full_name: str) -> Path:
        """Bare mirror of a repository (same layout as ``SyncEngine.mirror_path``)."""
        return Path(self.cfg.cache_dir) / "repos" / provider / f"{full_name}.git"

    def symbol_source(self, symbol_id: str | None = None, repo: str | None = None, path: str | None = None,
                      name: str | None = None, branch: str | None = None, context: int = 0,
                      max_lines: int = 200) -> dict[str, Any]:
        """Source lines of one symbol, read from the local bare mirror (``git cat-file``, no checkout).

        Look up by ``symbol_id`` (as returned by search/overlap) or by ``repo`` + ``path`` + ``name``
        (qualified name such as ``Flask.route``; optional ``branch``). Returns ``{"error": ...}`` on failure.
        """
        if not symbol_id:
            if not (repo and path and name):
                return {"error": "pass a symbol id, or repo + path + name"}
            symbol_id = queries.find_symbol_id(self.db, repo, path, name, branch=branch)
            if symbol_id is None:
                where = f"{repo}:{path}" + (f" on branch {branch}" if branch else "")
                return {"error": f"no symbol named {name!r} in {where}"}
        rows = queries.symbol_locations(self.db, symbol_id)
        if not rows:
            return {"error": f"symbol not found: {symbol_id} (ids change when the file changes: search again)"}
        sym, context = rows[0], max(context, 0)
        located = [r for r in rows if r["repo"]]
        if repo:  # prefer the requested repository's mirror
            located.sort(key=lambda r: repo not in (r["repo_id"], r["repo"], r["repo"].split("/")[-1]))
        content, src, tried = None, None, []
        for r in located:
            mpath = self.mirror_path(r["provider"], r["repo"])
            if mpath in tried:
                continue
            tried.append(mpath)
            if not (mpath / "HEAD").exists():
                continue
            try:
                content = mirror.read_blob(mpath, sym["blob_sha"])
            except mirror.GitError:
                continue
            src = r
            break
        if content is None:
            where = ", ".join(sorted({r["repo"] for r in located})) or "no branch references it"
            return {"error": f"no local mirror holds this file ({where}); mirrors live in "
                             f"{Path(self.cfg.cache_dir) / 'repos'}: run `org-code-graph sync` first "
                             "(e.g. after importing a database)", "id": symbol_id}
        lines = content.decode("utf-8", "replace").splitlines()
        start, end = int(sym["start_line"]), int(sym["end_line"] or sym["start_line"])
        first = max(1, start - context)
        last = min(len(lines), end + context)
        truncated = last - first + 1 > max_lines
        if truncated:
            last = first + max(max_lines, 1) - 1
        same_repo = [r for r in located if r["repo"] == src["repo"]]
        out: dict[str, Any] = {
            "id": sym["id"], "qualified_name": sym["qualified_name"], "kind": sym["kind"],
            "language": sym["language"], "signature": sym["signature"], "repo": src["repo"],
            "path": src["path"], "branches": sorted({r["branch"] for r in same_repo},
                                                    key=lambda b: (b != src["branch"], b)),
            "start_line": start, "end_line": end, "lines": f"{first}-{last}",
        }
        other_paths = sorted({r["path"] for r in same_repo} - {src["path"]})
        if other_paths:
            out["also_at"] = other_paths
        other_repos = sorted({r["repo"] for r in located} - {src["repo"]})
        if other_repos:
            out["also_in"] = other_repos
        if truncated:
            out["truncated"] = f"showing {last - first + 1} of {min(len(lines), end + context) - first + 1} lines; " \
                               "raise max_lines to see more"
        out["source"] = "\n".join(lines[first - 1 : last])
        return out

    def trace_calls(self, symbol_id: str | None = None, repo: str | None = None, path: str | None = None,
                    name: str | None = None, branch: str | None = None, direction: str = "callees",
                    depth: int = 1, max_nodes: int = 60) -> dict[str, Any]:
        """Callees and/or callers of one symbol on one branch (default branch unless ``branch``), resolved by
        name at query time. Look up by ``symbol_id`` or ``repo`` + ``path`` + ``name``. ``{"error": ...}`` on failure.
        """
        if direction not in queries.CALL_DIRECTIONS:
            return {"error": f"direction must be one of {', '.join(queries.CALL_DIRECTIONS)}"}
        if not symbol_id:
            if not (repo and path and name):
                return {"error": "pass a symbol id, or repo + path + name"}
            symbol_id = queries.find_symbol_id(self.db, repo, path, name, branch=branch)
            if symbol_id is None:
                where = f"{repo}:{path}" + (f" on branch {branch}" if branch else "")
                return {"error": f"no symbol named {name!r} in {where}"}
        locs = [r for r in queries.symbol_locations(self.db, symbol_id) if r["repo"]]
        if repo:
            locs = [r for r in locs if repo in (r["repo_id"], r["repo"], r["repo"].split("/")[-1])] or locs
        if branch:
            locs = [r for r in locs if r["branch"] == branch]
        if not locs:
            where = f" on branch {branch}" if branch else ""
            return {"error": f"symbol not found{where}: {symbol_id} (ids change when the file changes: search again)"}
        loc = locs[0]  # default branch first
        out = queries.trace_calls(self.db, symbol_id, f"{loc['repo_id']}@{loc['branch']}", direction=direction,
                                  depth=depth, max_nodes=max_nodes)
        if out is None:
            return {"error": f"symbol not found on {loc['repo']}@{loc['branch']}: {symbol_id}"}
        out = {"repo": loc["repo"], "branch": loc["branch"], **out}
        if self.index_version < 3:
            out["warning"] = "this index has no call data: run `org-code-graph sync --reindex`"
        return out

    # -- review / consolidation / contracts ------------------------------------------------------
    def review_changes(self, repo: str | None = None, branch: str | None = None, path: str | None = None,
                       base: str | None = None, duplicate_min_score: float = 0.92, overlap_min_score: float = 0.92,
                       include_tests: bool = True, max_symbols: int = 200) -> dict[str, Any]:
        """Symbol-level review of an indexed branch (``repo`` + ``branch``) or a local working tree (``path``)."""
        from org_code_graph.review import review_changes

        return review_changes(self, repo=repo, branch=branch, path=path, base=base,
                              duplicate_min_score=duplicate_min_score, overlap_min_score=overlap_min_score,
                              include_tests=include_tests, max_symbols=max_symbols)

    def consolidation_candidates(self, repo: str | None = None, min_score: float = 0.93, min_lines: int = 6,
                                 kinds: list[str] | None = None, cross_repo_only: bool = False,
                                 include_tests: bool = False, limit: int = 20) -> dict[str, Any]:
        from org_code_graph.consolidate import (
            DEFAULT_KINDS,
            find_consolidation_candidates,
        )

        return find_consolidation_candidates(self, repo=repo, min_score=min_score, min_lines=min_lines,
                                             kinds=tuple(kinds or DEFAULT_KINDS), cross_repo_only=cross_repo_only,
                                             include_tests=include_tests, limit=limit)

    def endpoints(self, query: str | None = None, method: str | None = None, repo: str | None = None,
                  all_branches: bool = False, unmatched: bool = False, limit: int = 50) -> dict[str, Any]:
        from org_code_graph.endpoints import trace_endpoint

        return trace_endpoint(self, query=query, method=method, repo=repo, all_branches=all_branches,
                              unmatched=unmatched, limit=limit)


def _embedding_meta(cfg: Config, embedder: Embedder) -> dict[str, Any]:
    model = cfg.embedding_model if cfg.embedding_backend != "hash" else "hash"
    return {"backend": cfg.embedding_backend, "model": model, "dim": embedder.dim}


def index_outdated_message(version: int) -> str:
    missing = []
    if version < 2:
        missing.append("import aliases are indexed as symbols")
    if version < 3:
        missing.append("call relationships (trace_calls) are missing")
    if version < 4:
        missing.append("embeddings ignore function bodies; clone hashes and HTTP endpoints are missing")
    if version < 5:
        missing.append("C# methods with multi-line attributed parameters are missing")
    if version < 6:
        missing.append("CALLS edges to CallName nodes and SIMILAR_TO similarity edges are missing "
                       "(duplicates similarity and call tracing fall back to slower paths)")
    detail = f" ({'; '.join(missing)})" if missing else ""
    return (f"the index was built with parser version {version} (current: {INDEX_VERSION}){detail}: "
            "run `org-code-graph sync --reindex`")


def open_app(cfg: Config, read_only: bool = False, fallback_read_only: bool = True,
             embedder: Embedder | None = None) -> App:
    db = open_db(cfg.db_path, read_only=read_only, fallback_read_only=fallback_read_only)
    embedder = embedder or make_embedder(cfg)
    app = App(cfg=cfg, db=db, embedder=embedder)
    meta = _embedding_meta(cfg, embedder)
    if not db.read_only:
        ensure_schema(db, dim=embedder.dim)
        rows = db.query("MERGE (m:OrgCodeGraphMeta {key:'embedding'}) ON CREATE SET m += $meta "
                        "RETURN m.backend AS backend, m.model AS model", {"meta": meta})
        app.engine = SyncEngine(db, embedder, cfg.cache_dir, ctags=cfg.ctags_path,
                                max_file_bytes=cfg.max_file_kb * 1024)
    else:
        rows = db.query("MATCH (m:OrgCodeGraphMeta {key:'embedding'}) RETURN m.backend AS backend, m.model AS model")
    version = queries.get_index_version(db)
    if version is None:  # empty database: it will be built with the current parser
        version = INDEX_VERSION
        if not db.read_only:
            queries.set_index_version(db, INDEX_VERSION)
    app.index_version = version
    if app.index_outdated:
        app.warnings.append(index_outdated_message(version))
    if rows and (rows[0]["backend"], rows[0]["model"]) != (meta["backend"], meta["model"]):
        app.warnings.append(f"index was built with {rows[0]['backend']}/{rows[0]['model']} but "
                            f"queries use {meta['backend']}/{meta['model']}; results will be poor")
    return app


# -- read-only cypher guard -------------------------------------------------------
_WRITE_RE = re.compile(
    r"\b(CREATE|MERGE|DELETE|DETACH|SET|REMOVE|DROP|ALTER|LOAD\s+CSV|FOREACH|GRANT|DENY|REVOKE|"
    r"IN\s+TRANSACTIONS|START\s+DATABASE|STOP\s+DATABASE)\b", re.IGNORECASE)
_STRIP_RE = re.compile(r"'(?:[^'\\]|\\.)*'|\"(?:[^\"\\]|\\.)*\"|`[^`]*`|//[^\n]*|/\*.*?\*/", re.DOTALL)


def assert_read_only_cypher(query: str) -> None:
    stripped = _STRIP_RE.sub(" ", query)
    m = _WRITE_RE.search(stripped)
    if m:
        raise ValueError(f"write clause not allowed in run_cypher: {m.group(1).upper()}")
    if re.search(r"\bCALL\s+(db|dbms)\.\w*(create|drop|set|clear|kill)", stripped, re.IGNORECASE):
        raise ValueError("write/admin procedures are not allowed in run_cypher")


def run_read_only_cypher(db: GraphDB, query: str, params: dict | None = None,
                         max_rows: int = 200) -> list[dict[str, Any]]:
    """Guarded read: keyword check + execution inside a transaction that is always rolled back."""
    assert_read_only_cypher(query)

    def _run(conn):
        if db.read_only:
            cur = conn.execute(query, params or {})
            return [dict(r) for _, r in zip(range(max_rows), cur)]
        conn.autocommit = False
        try:
            cur = conn.execute(query, params or {})
            return [dict(r) for _, r in zip(range(max_rows), cur)]
        finally:
            conn.rollback()
            conn.autocommit = True

    return db.call(_run)

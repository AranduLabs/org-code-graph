"""Shared wiring for CLI and MCP server."""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field
from typing import Any

from org_code_graph.config import Config, SourceConfig
from org_code_graph.db import queries
from org_code_graph.db.client import GraphDB, open_db
from org_code_graph.db.schema import ensure_schema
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


def _embedding_meta(cfg: Config, embedder: Embedder) -> dict[str, Any]:
    model = cfg.embedding_model if cfg.embedding_backend != "hash" else "hash"
    return {"backend": cfg.embedding_backend, "model": model, "dim": embedder.dim}


def index_outdated_message(version: int) -> str:
    return (f"the index was built with parser version {version} (current: {INDEX_VERSION}); some symbols are stale "
            "(e.g. import aliases indexed as symbols): run `org-code-graph sync --reindex`")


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

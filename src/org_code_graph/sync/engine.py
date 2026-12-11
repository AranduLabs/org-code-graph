"""Incremental, SHA-deduplicated multi-branch sync."""

from __future__ import annotations

import logging
import threading
import time
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath
from typing import Any, Callable

from org_code_graph.db import queries
from org_code_graph.db.client import GraphDB
from org_code_graph.git import mirror
from org_code_graph.git.providers.base import RepoInfo
from org_code_graph.parsing.embeddings import Embedder
from org_code_graph.sync.indexer import BlobInput, index_blobs

log = logging.getLogger(__name__)

# marker file/dir -> inferred topic
_TOPIC_MARKERS = {
    "package.json": "nodejs", "tsconfig.json": "typescript", "pyproject.toml": "python",
    "requirements.txt": "python", "setup.py": "python", "go.mod": "go", "Cargo.toml": "rust",
    "pom.xml": "java", "build.gradle": "java", "build.gradle.kts": "kotlin", "Gemfile": "ruby",
    "composer.json": "php", "Dockerfile": "docker", "docker-compose.yml": "docker",
    "docker-compose.yaml": "docker", "Chart.yaml": "helm", ".gitlab-ci.yml": "gitlab-ci",
    "next.config.js": "nextjs", "next.config.mjs": "nextjs", "vite.config.ts": "vite",
    "angular.json": "angular", "pubspec.yaml": "flutter", "serverless.yml": "serverless",
}
_TOPIC_SUFFIXES = {".tf": "terraform", ".csproj": "dotnet", ".sln": "dotnet", ".proto": "protobuf"}
_TOPIC_DIRS = {".github/workflows": "github-actions", "k8s": "kubernetes", "kubernetes": "kubernetes",
               "migrations": "database-migrations"}


@dataclass
class SyncReport:
    similarity_pairs: int = 0
    similarity_symbols: int = 0
    endpoint_aliases: int = 0
    call_edges_backfilled: int = 0
    repos_checked: int = 0
    branches_updated: int = 0
    branches_unchanged: int = 0
    branches_pruned: int = 0
    blobs_indexed: int = 0
    symbols_indexed: int = 0
    orphan_blobs_pruned: int = 0
    orphan_symbols_pruned: int = 0
    reindex: bool = False
    errors: list[str] = field(default_factory=list)
    duration_s: float = 0.0
    details: list[dict] = field(default_factory=list)

    def as_dict(self) -> dict:
        return asdict(self)


def infer_topics(paths: list[str]) -> list[str]:
    topics: set[str] = set()
    for p in paths:
        pp = PurePosixPath(p)
        if pp.name in _TOPIC_MARKERS and len(pp.parts) <= 3:
            topics.add(_TOPIC_MARKERS[pp.name])
        if pp.suffix in _TOPIC_SUFFIXES:
            topics.add(_TOPIC_SUFFIXES[pp.suffix])
        for d, t in _TOPIC_DIRS.items():
            if p.startswith(d + "/"):
                topics.add(t)
    return sorted(topics)


class SyncEngine:
    def __init__(self, db: GraphDB, embedder: Embedder, cache_dir: str | Path,
                 ctags: str | None = None, max_file_bytes: int = mirror.DEFAULT_MAX_FILE_BYTES,
                 on_event: Callable[[str, dict], None] | None = None):
        self.db = db
        self.embedder = embedder
        self.cache_dir = Path(cache_dir)
        self.ctags = ctags
        self.max_file_bytes = max_file_bytes
        self.on_event = on_event or (lambda kind, data: None)
        self._lock = threading.Lock()  # one sync at a time (scheduler vs. trigger_sync)
        self._similarity_symbols = 0
        self._reindex = False
        self._reindexed: set[str] = set()  # blobs already re-parsed during the current --reindex run

    def mirror_path(self, repo: RepoInfo) -> Path:
        return self.cache_dir / "repos" / repo.provider / f"{repo.full_name}.git"

    # -- public ------------------------------------------------------------------
    def sync(self, repos: list[RepoInfo], prune_missing_repos: bool = False, reindex: bool = False) -> SyncReport:
        """Incremental sync. ``reindex`` re-parses and re-embeds every blob of every branch (replacing
        their symbols) and rewrites all branches, even when their head commit did not move."""
        report = SyncReport(reindex=reindex)
        start = time.monotonic()
        with self._lock:
            self._reindex, self._reindexed = reindex, set()
            try:
                self._sync_repos(repos, report)
            finally:
                self._reindex, self._reindexed = False, set()
            if prune_missing_repos:
                self._prune_missing_repos({r.id for r in repos}, report)
            pruned = self.db.transaction(queries.prune_orphans)
            report.orphan_blobs_pruned = pruned["blobs"]
            report.orphan_symbols_pruned = pruned["symbols"]
            report.call_edges_backfilled = queries.backfill_call_edges(self.db)
            report.similarity_pairs = self._materialize_similarity()
            report.similarity_symbols = self._similarity_symbols
            report.endpoint_aliases = queries.materialize_endpoint_aliases(self.db)
        report.duration_s = round(time.monotonic() - start, 2)
        return report

    # -- internals -----------------------------------------------------------------
    def _sync_repos(self, repos: list[RepoInfo], report: SyncReport) -> None:
        for repo in repos:
            try:
                self._sync_repo(repo, report)
            except Exception as e:  # keep going on per-repo failures
                log.exception("sync failed for %s", repo.full_name)
                report.errors.append(f"{repo.full_name}: {e}")
                self.on_event("repo_error", {"repo": repo.full_name, "error": str(e)})

    def _sync_repo(self, repo: RepoInfo, report: SyncReport) -> None:
        report.repos_checked += 1
        self.on_event("repo_start", {"repo": repo.full_name})
        path = mirror.ensure_mirror(repo.clone_url, self.mirror_path(repo), token=repo.token,
                                    provider=repo.provider)
        default = repo.default_branch or mirror.default_branch(path)
        remote = mirror.list_branches(path, default=default)
        if default is None and remote:
            remote[0].is_default = True
            default = remote[0].name
        stored = queries.get_branches(self.db, repo.id)

        repo_props = {"id": repo.id, "name": repo.name, "full_name": repo.full_name, "url": repo.url,
                      "default_branch": default, "description": repo.description, "provider": repo.provider}

        def upsert_meta(tx):
            if repo.org:
                queries.upsert_organization(tx, repo.org.id, repo.org.name, repo.org.provider)
            queries.upsert_repository(tx, repo_props, repo.org.id if repo.org else None)
            queries.set_repo_topics(tx, repo.id, repo.topics, source="provider")
            if repo.languages:
                queries.set_repo_languages(tx, repo.id, repo.languages)

        self.db.transaction(upsert_meta)
        detail = {"repo": repo.full_name, "updated": [], "pruned": [], "blobs": 0}

        # default branch first so feature branches reuse its blobs
        for br in sorted(remote, key=lambda b: (not b.is_default, b.name)):
            prev = stored.get(br.name)
            branch_props = {"name": br.name, "commit_sha": br.commit_sha, "is_default": br.is_default,
                            "updated_at": br.updated_at, "author": br.author, "author_email": br.author_email}
            if prev and prev["commit_sha"] == br.commit_sha and not self._reindex:
                report.branches_unchanged += 1
                if prev.get("is_default") != br.is_default:
                    self.db.transaction(lambda tx: queries.upsert_branch(tx, repo.id, branch_props))
                continue
            entries = mirror.list_tree_blobs(path, br.commit_sha, self.max_file_bytes)
            n_blobs, n_syms = self._index_new_blobs(path, entries)
            report.blobs_indexed += n_blobs
            report.symbols_indexed += n_syms
            detail["blobs"] += n_blobs
            files = [{"path": e.path, "sha": e.sha} for e in entries]

            def write_branch(tx):
                bid = queries.upsert_branch(tx, repo.id, branch_props)
                queries.set_branch_files(tx, bid, files)

            self.db.transaction(write_branch)
            report.branches_updated += 1
            detail["updated"].append(br.name)
            self.on_event("branch_updated", {"repo": repo.full_name, "branch": br.name, "blobs": n_blobs,
                                             "symbols": n_syms})
            if br.is_default:
                self._enrich_default(repo, entries)

        remote_names = {b.name for b in remote}
        for name, prev in stored.items():
            if name not in remote_names:
                self.db.transaction(lambda tx, bid=prev["id"]: queries.delete_branch(tx, bid))
                report.branches_pruned += 1
                detail["pruned"].append(name)
                self.on_event("branch_pruned", {"repo": repo.full_name, "branch": name})

        now = datetime.now(timezone.utc).isoformat(timespec="seconds")
        self.db.query("MATCH (r:Repository {id:$r}) SET r.last_synced_at=$t", {"r": repo.id, "t": now})
        report.details.append(detail)

    def _index_new_blobs(self, path: Path, entries: list[mirror.TreeEntry]) -> tuple[int, int]:
        sizes = {e.sha: e for e in entries}
        existing = queries.blob_sha_exists(self.db, sizes)  # the database reports what it has
        new = [sha for sha in sizes if not existing.get(sha)]
        n_blobs, n_syms = self._index_chunks(path, new, sizes, replace=False)
        if self._reindex:
            stale = [sha for sha in sizes if sha in existing and sha not in self._reindexed]
            b, s = self._index_chunks(path, stale, sizes, replace=True)
            n_blobs, n_syms = n_blobs + b, n_syms + s
            self._reindexed.update(sizes)
        return n_blobs, n_syms

    def _index_chunks(self, path: Path, shas: list[str], sizes: dict[str, mirror.TreeEntry],
                      replace: bool) -> tuple[int, int]:
        n_blobs = n_syms = 0
        for i in range(0, len(shas), 500):
            chunk = shas[i : i + 500]
            contents = mirror.read_blobs(path, chunk)
            inputs, skipped = [], []
            for sha in chunk:
                data = contents.get(sha)
                if data is None:
                    continue
                if mirror.is_binary(data):
                    skipped.append(sha)
                    continue
                inputs.append(BlobInput(sha=sha, path=sizes[sha].path, content=data))
            b, s = index_blobs(self.db, self.embedder, inputs, ctags=self.ctags, replace=replace)
            n_blobs += b
            n_syms += s
            if skipped:  # binary blobs still exist as files of the branch
                self.db.query("UNWIND $s AS sha MERGE (f:FileBlob {sha:sha}) SET f.binary=true", {"s": skipped})
            self.db.query("UNWIND $rows AS r MATCH (f:FileBlob {sha:r.sha}) SET f.size=r.size",
                          {"rows": [{"sha": sha, "size": sizes[sha].size} for sha in chunk]})
        return n_blobs, n_syms

    def _enrich_default(self, repo: RepoInfo, entries: list[mirror.TreeEntry]) -> None:
        topics = infer_topics([e.path for e in entries])
        self.db.transaction(lambda tx: queries.set_repo_topics(tx, repo.id, topics, source="inferred"))
        if repo.languages:
            return
        # no provider language stats (e.g. local repos): derive from indexed blob sizes
        rows = self.db.query(
            "MATCH (:Repository {id:$r})-[:HAS_BRANCH]->(b:Branch {is_default:true})-[:CONTAINS_FILE]->(f:FileBlob) "
            "WHERE f.language IS NOT NULL RETURN f.language AS lang, sum(f.size) AS bytes", {"r": repo.id})
        langs = {r["lang"]: int(r["bytes"] or 0) for r in rows}
        from org_code_graph.git.providers.base import normalize_percentages

        self.db.transaction(lambda tx: queries.set_repo_languages(tx, repo.id, normalize_percentages(langs)))

    def _materialize_similarity(self) -> int:
        """Write SIMILAR_TO edges for default-branch consolidation candidates that do not have them yet.

        One vector-index search per symbol, run inside Relate (``similarity_search_pairs``); edges are
        stored once and every later duplicates/review query is a traversal. Incremental syncs only see
        new symbols (``sim_done``), so the cost is proportional to what changed; a full ``--reindex`` of
        a large corpus pays it once.
        """
        from org_code_graph import consolidate
        rows = consolidate.similarity_candidates(self.db, with_embedding=True)
        todo = [r for r in rows if not r.get("sim_done")]
        self._similarity_symbols = len(todo)
        if not todo:
            return 0
        pairs: list[dict[str, Any]] = []
        for start in range(0, len(todo), 256):
            batch = todo[start:start + 256]
            found = queries.similarity_search_pairs(
                self.db, [{"id": r["id"], "v": r["embedding"]} for r in batch])
            pairs.extend(found)
            queries.write_similarity_pairs(self.db, found, done_ids=[r["id"] for r in batch])
        return len(pairs)

    def _prune_missing_repos(self, keep: set[str], report: SyncReport) -> None:
        rows = self.db.query("MATCH (r:Repository) RETURN r.id AS id")
        for row in rows:
            if row["id"] not in keep:
                self.db.query("MATCH (r:Repository {id:$r}) OPTIONAL MATCH (r)-[:HAS_BRANCH]->(b:Branch) "
                              "DETACH DELETE b, r", {"r": row["id"]})
                report.details.append({"repo": row["id"], "removed": True})

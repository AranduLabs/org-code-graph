"""Baseline adapters: uniform interface for all contenders.

Each adapter exposes:
    search(query: str, k: int = 10) -> list[Hit]        # BENCH-1
    overlap(query: str) -> list[OverlapHit]             # BENCH-2
    reachable_branches(repo: str) -> set[str]           # BENCH-3 introspection

Hit: (repo, path, symbol|None, score) — score may be None for literal tools.
All adapters are timed by the runner via a shared context.

Contenders:
    G    org-code-graph (MCP tools / direct API)
    B0   ripgrep over the default-branch worktree
    B1   git+ctags symbol index (default branch)
    B2   provider-native search (GitHub/GitLab API; default branch only)
    B3   LLM-direct (no tool)  — stubbed; run via agent harness in BENCH-5
    B4   ripgrep + LLM rerank of top-50
    B5   ctags index + ripgrep combo
"""

from __future__ import annotations

import json
import os
import sys
import subprocess
import time
from dataclasses import dataclass, field

CTAGS = os.environ.get("ORG_CODE_GRAPH_CTAGS", "/opt/homebrew/bin/ctags")
CORPUS = os.environ.get("OcgBenchCORPUS", os.path.expanduser(
    "~/Documents/brusmat/relate/org-fixture/test-corpus"))
K_DEFAULT = 10


@dataclass
class Hit:
    repo: str            # e.g. "heliora/device-simulator"
    path: str | None
    symbol: str | None
    score: float | None = None
    branch: str | None = None   # only branch-aware tools fill this
    paths: list | None = None   # all file paths across locations (G)


@dataclass
class OverlapHit:
    repo: str
    branch: str
    score: float | None = None
    symbol: str | None = None


@dataclass
class Stats:
    calls: int = 0
    seconds: float = 0.0
    tokens: int = 0
    extra: dict = field(default_factory=dict)


def _repo_dir(repo: str, branch: str = "") -> str:
    return os.path.join(CORPUS, repo)


def _sh(cmd: list[str], cwd: str | None = None, timeout: int = 120) -> str:
    r = subprocess.run(cmd, capture_output=True, text=True, cwd=cwd, timeout=timeout)
    return r.stdout


def repos() -> list[str]:
    out = []
    for org in sorted(os.listdir(CORPUS)):
        p = os.path.join(CORPUS, org)
        if not os.path.isdir(p) or org.startswith("."):
            continue
        for r in sorted(os.listdir(p)):
            if os.path.isdir(os.path.join(p, r, ".git")):
                out.append(f"{org}/{r}")
    return out


def default_branch(repo: str) -> str:
    d = _repo_dir(repo)
    out = _sh(["git", "-C", d, "symbolic-ref", "--short", "HEAD"]).strip() or "master"
    return out


# ---------------------------------------------------------------------------
# G — org-code-graph
# ---------------------------------------------------------------------------

class OrgCodeGraph:
    name = "G"

    def __init__(self, db_path: str):
        self.db_path = db_path
        self.stats = Stats()
        from org_code_graph.config import load_config  # noqa: E402
        from org_code_graph.db.client import GraphDB  # noqa: E402
        from org_code_graph.db import queries  # noqa: E402
        from org_code_graph.parsing.embeddings import FastEmbedder  # noqa: E402
        cfg = load_config(os.path.join(os.path.dirname(__file__), "..", "..", "..",
                                        "sync-heliora", "org-code-graph.yaml"))
        self.db = GraphDB(self.db_path, read_only=True)
        self.queries = queries
        self.embedder = FastEmbedder(cache_dir=os.path.dirname(self.db_path))

    def search(self, query: str, k: int = K_DEFAULT) -> list[Hit]:
        t0 = time.time()
        self.stats.calls += 1
        vec = self.embedder.embed_query(query)
        rows = self.queries.find_similar_implementations(self.db, vec, top_k=k)
        hits = []
        for r in rows:
            locs = r.get("locations") or [{}]
            paths = [l.get("path") for l in locs if l.get("path")]
            hits.append(Hit(repo=self._map_repo(r.get("repo")),
                             path=locs[0].get("path"), symbol=r.get("name"),
                             score=r.get("score"), paths=paths))
        self.stats.seconds += time.time() - t0
        return hits

    @staticmethod
    def _map_repo(full_name: str) -> str:
        """'Heliora-Labss/x' -> 'heliora/x'; 'vireo-health1/<subgroup>/x' -> 'vireo/x'."""
        if not full_name:
            return ""
        parts = full_name.split("/")
        if parts[0] == "Heliora-Labss":
            return f"heliora/{parts[-1]}"
        return f"vireo/{parts[-1]}"

    def overlap(self, query: str) -> list[OverlapHit]:
        t0 = time.time()
        self.stats.calls += 1
        vec = self.embedder.embed_query(query)
        rows = self.queries.check_branch_overlap(self.db, vec, top_k=10,
                                                  min_score=0.8,
                                                  ignore_branches=["intg"])
        self.stats.seconds += time.time() - t0
        out = []
        for r in rows:
            repo = self._map_repo(r.get("repo"))
            for loc in r.get("locations") or []:
                out.append(OverlapHit(repo=repo, branch=loc.get("branch") or "",
                                      symbol=r.get("name"), score=r.get("score")))
        return out


# ---------------------------------------------------------------------------
# B0 — ripgrep (default branch worktree)
# ---------------------------------------------------------------------------

class Ripgrep:
    name = "B0"

    def __init__(self):
        self.stats = Stats()

    def search(self, query: str, k: int = K_DEFAULT) -> list[Hit]:
        t0 = time.time()
        self.stats.calls += 1
        words = [w for w in query.split() if len(w) > 3][:4]
        pattern = "|".join(words) if words else query
        hits = []
        for repo in repos():
            d = _repo_dir(repo)
            # default-branch worktree as-is (what an agent would have checked out)
            try:
                out = _sh(["rg", "-l", "--no-messages", "-i", pattern, d], timeout=30)
            except subprocess.TimeoutExpired:
                continue
            for path in out.splitlines()[:3]:
                hits.append(Hit(repo=repo, path=os.path.relpath(path, d), symbol=None))
            if len(hits) >= k * 3:
                break
        self.stats.seconds += time.time() - t0
        return hits[: k * 3]

    def overlap(self, query: str) -> list[OverlapHit]:
        return []  # branch-blind by construction (that's the point of the baseline)


# ---------------------------------------------------------------------------
# B1 — git + ctags index (default branch)
# ---------------------------------------------------------------------------

class CtagsIndex:
    name = "B1"

    def __init__(self):
        self.stats = Stats()
        self._cache: dict[str, list[tuple[str, str]]] = {}
        self._built = False

    def _index(self, repo: str) -> list[tuple[str, str]]:
        if not self._built:
            t0 = time.time()
            for r in repos():
                d = _repo_dir(r)
                out = _sh([CTAGS, "-x", "--_xformat=%N\t%F\t%n", "-R", d], timeout=600)
                syms = []
                for line in out.splitlines():
                    try:
                        sym, path, _lineno = line.split("\t", 2)
                        syms.append((sym, os.path.relpath(path, d)))
                    except ValueError:
                        continue
                self._cache[r] = syms
            self.stats.extra.setdefault("build_seconds", 0.0)
            self.stats.extra["build_seconds"] += time.time() - t0
            self._built = True
        return self._cache.get(repo, [])

    def search(self, query: str, k: int = K_DEFAULT) -> list[Hit]:
        t0 = time.time()
        self.stats.calls += 1
        words = {w.lower() for w in query.split() if len(w) > 3}
        long_words = {w for w in words if len(w) >= 6}
        exact, partial = [], []
        for repo in repos():
            for sym, path in self._index(repo):
                if sym.lower() in words:
                    exact.append(Hit(repo=repo, path=path, symbol=sym))
                elif long_words and any(w in sym.lower() for w in long_words):
                    partial.append(Hit(repo=repo, path=path, symbol=sym))
        self.stats.seconds += time.time() - t0
        return (exact + partial)[: k * 3]

    def overlap(self, query: str) -> list[OverlapHit]:
        return []  # default-branch symbol index: no branch awareness


# ---------------------------------------------------------------------------
# B2 — provider-native search (GitHub/GitLab code search API; default branch)
# ---------------------------------------------------------------------------

class ProviderSearch:
    name = "B2"

    def __init__(self):
        self.stats = Stats()
        self.stats.extra["rate_limit_hits"] = 0

    def search(self, query: str, k: int = K_DEFAULT) -> list[Hit]:
        t0 = time.time()
        self.stats.calls += 1
        hits = []
        gh_token = os.environ.get("GITHUB_TOKEN")
        for repo in repos():
            org, name = repo.split("/")
            if org == "heliora":
                # GitHub code search API: default branch only, rate limited
                r = subprocess.run(
                    ["gh", "api", f"search/code?q=repo:Heliora-Labss/{name}+{query.replace(' ', '+')}",
                     "--jq", ".items[:3][].path"],
                    capture_output=True, text=True, timeout=30)
                if r.returncode != 0:
                    self.stats.extra["rate_limit_hits"] = self.stats.extra.get("rate_limit_hits", 0) + 1
                    continue
                for path in r.stdout.splitlines():
                    hits.append(Hit(repo=repo, path=path, symbol=None))
            else:
                # GitLab project search: default branch only
                pid = self._glab_pid(name)
                if pid is None:
                    continue
                r = subprocess.run(
                    ["glab", "api", f"projects/{pid}/search?scope=blobs&search={query.replace(' ', '%20')}",
                     "--paginate"],
                    capture_output=True, text=True, timeout=30)
                if r.returncode != 0:
                    self.stats.extra["rate_limit_hits"] = self.stats.extra.get("rate_limit_hits", 0) + 1
                    continue
                try:
                    import json as _json
                    for item in _json.loads(r.stdout or "[]")[:3]:
                        hits.append(Hit(repo=repo, path=item.get("path"), symbol=None))
                except Exception:
                    continue
            if len(hits) >= k * 3:
                break
            time.sleep(1.0)   # be polite to the APIs; counted in wall time
        self.stats.seconds += time.time() - t0
        return hits[: k * 3]

    def _glab_pid(self, name: str) -> int | None:
        r = subprocess.run(["glab", "api", "groups/149417710/projects?per_page=100&include_subgroups=true&search=" + name],
                           capture_output=True, text=True, timeout=30)
        try:
            import json as _json
            ps = _json.loads(r.stdout or "[]")
            return next((p["id"] for p in ps if p["path"] == name), None)
        except Exception:
            return None

    def overlap(self, query: str) -> list[OverlapHit]:
        return []  # provider search: default branch only


# ---------------------------------------------------------------------------
# B4 — ripgrep + LLM rerank (needs an LLM; degenerates to substring scoring
# offline so the harness runs without API keys; set OcgBenchLLM=1 to use real)
# ---------------------------------------------------------------------------

class RipgrepLLM(Ripgrep):
    name = "B4"

    def __init__(self):
        super().__init__()
        self.stats.extra["llm"] = os.environ.get("OcgBenchLLM") == "1"

    def search(self, query: str, k: int = K_DEFAULT) -> list[Hit]:
        broad = super().search(query, k=50)
        if not self.stats.extra.get("llm"):
            # deterministic offline rerank: overlap of query terms in path
            qs = {w.lower() for w in query.split() if len(w) > 3}
            def score(h: Hit) -> float:
                ps = set((h.path or "").lower().replace("/", ".").split("."))
                return len(qs & ps)
            return sorted(broad, key=score, reverse=True)[: K_DEFAULT * 3]
        # real LLM rerank would go here (agent harness covers it in BENCH-5)
        return broad[: K_DEFAULT * 3]


# ---------------------------------------------------------------------------
# B5 — ctags index + ripgrep combo (default branch)
# ---------------------------------------------------------------------------

class CtagsRipgrep(CtagsIndex):
    name = "B5"

    def search(self, query: str, k: int = K_DEFAULT) -> list[Hit]:
        t0 = time.time()
        words = [w for w in query.split() if len(w) > 3][:4]
        pattern = "|".join(words) if words else query
        hits = []
        for repo in repos():
            d = _repo_dir(repo)
            out = _sh(["rg", "-l", "--no-messages", "-i", pattern, d], timeout=30)
            files = set(out.splitlines())
            if not files:
                continue
            for sym, path in self._index(repo):
                if os.path.join(d, path) in files and any(
                        w in sym.lower() for w in words):
                    hits.append(Hit(repo=repo, path=path, symbol=sym))
                    if len(hits) >= k * 3:
                        self.stats.seconds += time.time() - t0
                        return hits
        self.stats.seconds += time.time() - t0
        return hits[: k * 3]


CONTENDERS = ["G", "B0", "B1", "B2", "B4", "B5", "C", "F"]


def make(contender: str, db_path: str) -> object:
    if contender == "G":
        return OrgCodeGraph(db_path)
    if contender == "B0":
        return Ripgrep()
    if contender == "B1":
        return CtagsIndex()
    if contender == "B2":
        return ProviderSearch()
    if contender == "B4":
        return RipgrepLLM()
    if contender == "B5":
        return CtagsRipgrep()
    if contender == "C":
        from adversaries import CodebaseMemoryMcp
        return CodebaseMemoryMcp()
    if contender == "F":
        from adversaries import Graphify
        return Graphify()
    raise ValueError(contender)
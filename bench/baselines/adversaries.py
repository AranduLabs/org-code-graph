"""Real adversaries: codebase-memory-mcp (CBM) and graphify.

Both index the *checked-out tree* (default branch) — branch-blind like the other
baselines, but with much stronger retrieval than grep/ctags:

  C  codebase-memory-mcp — pure-C MCP server; BM25 over camelCase-split symbols
     with structural boosting (Functions +10, Routes +8, Classes +5) and optional
     semantic (min-cosine) scoring. Requires a prior `index_repository` per repo.
  F  graphify — tree-sitter AST knowledge graph (graph.json per repo, built with
     `graphify extract . --code-only`). Node match over id/label/doc; no vector
     store. Traversal CLI (path/explain) exists but the skill's search is
     name/label based — we score the same way, deterministically.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import time

from adapters import CORPUS, Hit, OverlapHit, Stats, repos, _repo_dir

CBM = os.environ.get("CBM_BIN", "codebase-memory-mcp")
GRAPHIFY_OUT = "graphify-out/graph.json"

STOPWORDS = {"the", "and", "for", "with", "from", "where", "which", "this",
             "that", "your", "are", "was", "are", "into", "over", "when",
             "how", "who", "why", "what", "every", "all", "any"}


def _cbm_project(repo: str) -> str:
    return repo.replace("/", "_")


class CodebaseMemoryMcp:
    """codebase-memory-mcp (CBM): BM25+structural-boost search_graph per project."""

    name = "C"

    def __init__(self):
        self.stats = Stats()
        self.stats.extra["per_call_s"] = True

    def _search(self, query: str, k: int) -> list[Hit]:
        hits = []
        # search_graph is per-project: query every corpus repo, merge, rank
        for repo in repos():
            r = subprocess.run(
                [CBM, "cli", "search_graph", "--project", _cbm_project(repo),
                 "--query", query, "--limit", str(max(k, 10))],
                capture_output=True, text=True, timeout=60)
            if r.returncode != 0:
                continue
            try:
                # strip the deprecation/log noise lines, keep last JSON
                lines = [l for l in r.stdout.splitlines() if l.strip().startswith("{")]
                data = json.loads(lines[-1]) if lines else {}
            except Exception:
                continue
            for row in (data.get("results") or [])[:k]:
                hits.append(Hit(
                    repo=repo,
                    path=row.get("file_path"),
                    symbol=row.get("name") or None,
                    # rank is negative BM25 score; invert for comparison
                    score=(-row["rank"] if isinstance(row.get("rank"), (int, float)) else None)))
        # merge across per-project results and rank by BM25 score
        hits.sort(key=lambda h: (h.score if h.score is not None else float("-inf")), reverse=True)
        return hits

    def search(self, query: str, k: int = 10) -> list[Hit]:
        t0 = time.time()
        self.stats.calls += 1
        try:
            hits = self._search(query, k)
        except Exception:
            hits = []
        self.stats.seconds += time.time() - t0
        return hits[: k * 3]

    def overlap(self, query: str) -> list[OverlapHit]:
        return []  # branch-blind: indexes the checked-out tree only


class Graphify:
    """graphify: AST knowledge-graph node match (deterministic, no vectors)."""

    name = "F"

    def __init__(self):
        self.stats = Stats()
        self._graphs: dict[str, dict] = {}
        t0 = time.time()
        for repo in repos():
            p = os.path.join(_repo_dir(repo), GRAPHIFY_OUT)
            try:
                self._graphs[repo] = json.load(open(p))
            except Exception:
                self._graphs[repo] = {"nodes": [], "edges": []}
        self.stats.extra["load_s"] = round(time.time() - t0, 1)

    @staticmethod
    def _node_text(n: dict) -> str:
        parts = [str(n.get("id", "")), str(n.get("label", ""))]
        for k in ("name", "summary", "doc", "purpose", "description"):
            v = n.get(k)
            if v:
                parts.append(str(v))
        return " ".join(parts)

    @staticmethod
    def _symbol_of(n: dict) -> str | None:
        """Best-effort symbol name from a graphify node.

        Labels are the file name for file nodes or the symbol text for code
        nodes ("main()", "KafkaPublisher"). Node ids carry the file path
        prefix (foo/bar.py -> foo_bar_<symbol>)."""
        label = str(n.get("label", ""))
        if label and not label.rstrip("() ").endswith((".py", ".ts", ".go", ".rs", ".js")):
            return label.strip("()").split("/")[-1] or None
        nid = str(n.get("id", ""))
        sf = str(n.get("source_file") or "")
        prefix = re.sub(r"[/.]", "_", sf.rsplit(".", 1)[0]) + "_" if sf else ""
        sym = nid[len(prefix):] if prefix and nid.startswith(prefix) else nid
        return sym or None

    def search(self, query: str, k: int = 10) -> list[Hit]:
        t0 = time.time()
        self.stats.calls += 1
        # camelCase split FIRST (case-sensitive), then lowercase
        raw = re.split(r"[^A-Za-z0-9]+", query)
        parts = []
        for w in raw:
            parts += re.findall(r"[A-Z]?[a-z]+|[A-Z]+(?![a-z])|\d+", w)
        words = [p.lower() for p in parts if len(p) > 2]
        words = [w for w in dict.fromkeys(words) if w not in STOPWORDS]
        hits = []
        for repo, g in self._graphs.items():
            src_map = {}
            for n in g.get("nodes", []):
                if n.get("file_type") != "code":
                    continue
                text = self._node_text(n)
                if not any(w in text.lower() for w in words):
                    continue
                score = sum(1 for w in words if w in text.lower()) / max(len(words), 1)
                # prefer code nodes with names (functions/classes) over file nodes
                nid = str(n.get("id", ""))
                is_file = nid.endswith(("_py", "_ts", "_go")) or "/" in str(n.get("source_file") or "")[:0] + ""
                hits.append(Hit(
                    repo=repo,
                    path=n.get("source_file"),
                    symbol=self._symbol_of(n),
                    score=score))
        hits.sort(key=lambda h: (h.score or 0), reverse=True)
        self.stats.seconds += time.time() - t0
        return hits[: k * 3]

    def overlap(self, query: str) -> list[OverlapHit]:
        return []  # branch-blind: built from the checked-out tree only
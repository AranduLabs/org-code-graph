"""Consolidation candidates: code that exists more than once across the default branches of the organization.

Three signals, strongest first:

* **exact copy**: the same blob or the same body (``body_hash``) at several places;
* **clone**: the same token structure with names and literals abstracted (``shape_hash``): copy-paste-rename;
* **similar**: embeddings closer than ``min_score`` (Relate's cosine scale, 0.5 = unrelated): same job, written
  differently.

Pairs are merged into clusters (union-find). Each cluster says whether it spans repositories (candidate for a
shared library) or lives in one (candidate for an internal helper), with every member's location and ``id``.
Similarity is computed in-process with numpy over the default branches' symbols (blocks of 1,024 rows), which
takes seconds for tens of thousands of symbols.
"""

from __future__ import annotations

import re
from typing import TYPE_CHECKING, Any

from org_code_graph.db import queries

if TYPE_CHECKING:
    from org_code_graph.app import App

DEFAULT_KINDS = ("function", "method")
DEFAULT_MIN_SCORE = 0.93
DEFAULT_MIN_LINES = 6
MAX_GROUP = 25  # a body/shape shared by more symbols is boilerplate (record ctors, interface declarations)
MAX_CLUSTER = 20  # clusters stop growing here: chains would merge unrelated code
MAX_SIMILAR_CLUSTER = 4  # embedding similarity is not transitive: a "similar" edge only joins small groups
MAX_CLUSTER_MEMBERS = 12
# methods every class re-implements: same name and shape by design, not duplication
_PROTOCOL_NAMES = {"__init__", "__repr__", "__str__", "__eq__", "__hash__", "__len__", "__iter__", "__enter__",
                   "__exit__", "toString", "equals", "hashCode", "constructor", "render", "String", "Error",
                   "ToString", "Equals", "GetHashCode", "Dispose", "main", "setUp", "tearDown"}


class _DSU:
    def __init__(self, n: int):
        self.p = list(range(n))
        self.size = [1] * n

    def find(self, x: int) -> int:
        while self.p[x] != x:
            self.p[x] = self.p[self.p[x]]
            x = self.p[x]
        return x

    def union(self, a: int, b: int, cap: int | None = None) -> bool:
        """Merge the sets of ``a`` and ``b`` unless the result would exceed ``cap``. True when linked."""
        ra, rb = self.find(a), self.find(b)
        if ra == rb:
            return True
        if cap is not None and self.size[ra] + self.size[rb] > cap:
            return False
        lo, hi = min(ra, rb), max(ra, rb)
        self.p[hi] = lo
        self.size[lo] += self.size[hi]
        return True


def find_consolidation_candidates(app: App, repo: str | None = None, min_score: float = DEFAULT_MIN_SCORE,
                                  min_lines: int = DEFAULT_MIN_LINES, kinds: tuple[str, ...] | list[str] = DEFAULT_KINDS,
                                  cross_repo_only: bool = False, include_tests: bool = False,
                                  include_hidden: bool = False, limit: int = 20) -> dict[str, Any]:
    """Clusters of duplicated code. ``repo`` keeps clusters with at least one member in that repository.
    ``include_hidden`` also considers tooling under dot-directories (``.github/``, ``.agents/``, ``.specify/``)."""
    rows = similarity_candidates(app.db, include_tests=include_tests, include_hidden=include_hidden,
                                 min_lines=min_lines, kinds=tuple(kinds))
    rows = [r for r in rows if r["name"] not in _PROTOCOL_NAMES]
    rows = [r for r in rows if not _is_constructor(r)]  # DI/record constructors share one shape by design
    # one node per (symbol, repo, path); the same symbol id at several places is an exact copy
    nodes: list[dict[str, Any]] = []
    seen = set()
    for r in rows:
        k = (r["id"], r["repo"], r["path"])
        if k in seen:
            continue
        seen.add(k)
        nodes.append(r)
    n = len(nodes)
    dsu = _DSU(n)
    edge: dict[tuple[int, int], tuple[str, float]] = {}
    candidates: list[tuple[int, int, str, float]] = []
    rank = {"exact copy": 3, "clone": 2, "similar": 1}

    def link(a: int, b: int, kind: str, score: float) -> None:
        if a != b and not _same_place(nodes[a], nodes[b]):
            candidates.append((min(a, b), max(a, b), kind, score))

    boilerplate: set[int] = set()
    for attr, kind in (("id", "exact copy"), ("body_hash", "exact copy"), ("shape_hash", "clone")):
        groups: dict[tuple[str, str | None], list[int]] = {}
        for i, r in enumerate(nodes):
            if r.get(attr):  # a structural match only counts within one language
                groups.setdefault((r[attr], r.get("language") if attr == "shape_hash" else None), []).append(i)
        for members in groups.values():
            if attr == "shape_hash" and len(members) > MAX_GROUP:  # a shape shared by many symbols is boilerplate
                boilerplate.update(members)
            elif len(members) > 1:
                for j in members[1:]:
                    # anchor on the first member in another place (overloads share repo/path/name)
                    anchor = next((m for m in members if m != j and not _same_place(nodes[m], nodes[j])), None)
                    if anchor is not None:
                        link(anchor, j, kind, 1.0)

    _similar_pairs(app, nodes, min_score, link, skip=boilerplate)
    # strongest evidence first; a cluster does not grow past MAX_CLUSTER
    for a, b, kind, score in sorted(candidates, key=lambda c: (-rank[c[2]], -c[3])):
        cap = {"exact copy": None, "clone": MAX_CLUSTER, "similar": MAX_SIMILAR_CLUSTER}[kind]
        if (a, b) in edge or not dsu.union(a, b, cap=cap):
            continue
        edge[(a, b)] = (kind, score)

    clusters: dict[int, list[int]] = {}
    for i in {i for pair in edge for i in pair}:
        clusters.setdefault(dsu.find(i), []).append(i)
    cluster_edges: dict[int, list[tuple[str, float]]] = {}
    for (a, _), val in edge.items():
        cluster_edges.setdefault(dsu.find(a), []).append(val)
    out_clusters = []
    for root, members in clusters.items():
        if len(members) < 2:
            continue
        repos = sorted({nodes[i]["repo"] for i in members})
        if cross_repo_only and len(repos) < 2:
            continue
        if repo and not any(repo in (nodes[i]["repo"], nodes[i]["repo"].split("/")[-1]) for i in members):
            continue
        kinds_in = [k for k, _ in cluster_edges[root]]
        scores = [sc for _, sc in cluster_edges[root]]
        weakest = min(kinds_in, key=lambda k: rank[k])  # what holds for every member of the cluster
        lines = sum(int(nodes[i].get("loc") or 0) for i in members)
        dup_lines = lines - max(int(nodes[i].get("loc") or 0) for i in members)
        ms = sorted(members, key=lambda i: (nodes[i]["repo"], nodes[i]["path"], nodes[i].get("start_line") or 0))
        out_clusters.append({
            "match": weakest, "repos": repos, "cross_repo": len(repos) > 1, "size": len(members),
            "duplicated_lines": dup_lines, "min_score": round(min(scores), 4) if scores else None,
            "languages": sorted({nodes[i].get("language") or "?" for i in members}),
            "suggestion": _suggestion(repos, {nodes[i].get("language") for i in members}),
            "members": [_member(nodes[i]) for i in ms[:MAX_CLUSTER_MEMBERS]],
            **({"more_members": len(ms) - MAX_CLUSTER_MEMBERS} if len(ms) > MAX_CLUSTER_MEMBERS else {}),
        })
    order = {"exact copy": 0, "clone": 1, "similar": 2}
    out_clusters.sort(key=lambda c: (order[c["match"]], not c["cross_repo"], -c["duplicated_lines"]))
    total = len(out_clusters)
    return {"symbols_compared": n, "min_score": min_score, "min_lines": min_lines, "clusters_found": total,
            "duplicated_lines": sum(c["duplicated_lines"] for c in out_clusters),
            "clusters": out_clusters[:limit], **({"truncated": True} if total > limit else {})}


# generated code duplicates by design: EF migrations/snapshots, designer files, generated API clients
_GENERATED_PATH = re.compile(r"(?i:(^|/)(migrations|generated|__generated__)/)"
                             r"|\.(Designer|g|g\.i|generated)\.cs$|ModelSnapshot\.cs$"
                             r"|\.(gen|generated)\.[jt]sx?$|\.d\.ts$|_pb2(_grpc)?\.py$|\.pb\.go$")


def _is_constructor(r: dict[str, Any]) -> bool:
    q = (r.get("qualified_name") or "").split("(", 1)[0]
    parts = q.replace("::", ".").split(".")
    if len(parts) >= 2 and parts[-1] == parts[-2]:
        return True
    # C# positional records: `record Foo(int A, ...)` is indexed as a method named like a type, without a body
    name = r.get("name") or ""
    return r.get("language") == "C#" and "." not in q and name[:1].isupper() and name.endswith(
        ("Command", "Query", "Dto", "Result", "Request", "Response", "Snapshot", "Status", "Input", "Model"))


def _suggestion(repos: list[str], languages: set[str | None]) -> str:
    langs = sorted(lang for lang in languages if lang)
    if len(langs) > 1:
        return ("the same logic in different languages (" + ", ".join(langs)
                + "): keep one source of truth (e.g. the API computes it, or share it through the contract)")
    if len(repos) == 1:
        return "extract one helper inside " + repos[0]
    return "extract into a shared package used by " + ", ".join(repos)


def _same_place(a: dict[str, Any], b: dict[str, Any]) -> bool:
    """Same file and name: overloads / property getter+setter, not duplication."""
    return a["repo"] == b["repo"] and a["path"] == b["path"] and a["qualified_name"] == b["qualified_name"]


def _member(r: dict[str, Any]) -> dict[str, Any]:
    return {k: r.get(k) for k in ("repo", "path", "qualified_name", "kind", "signature", "start_line", "end_line",
                                  "loc", "id")}


def similarity_candidates(db, include_tests: bool = True, include_hidden: bool = True,
                         min_lines: int = DEFAULT_MIN_LINES, kinds: tuple[str, ...] = DEFAULT_KINDS,
                         with_embedding: bool = False) -> list[dict[str, Any]]:
    """Default-branch symbols eligible for similarity comparison: one representative row per symbol id,
    of the kinds that can be duplicated, long enough, not generated code. Tests and hidden tooling are
    part of the widest set (the sync engine materializes SIMILAR_TO over it, so every query variant —
    ``include_tests``/``include_hidden`` default to False here — finds its edges)."""
    rows = queries.default_branch_symbols(db, None, kinds=list(kinds), min_loc=min_lines,
                                          with_embedding=with_embedding)
    if not include_tests:
        rows = [r for r in rows if not queries.is_test_path(r["path"] or "")]
    if not include_hidden:
        rows = [r for r in rows if not any(part.startswith(".") and part not in (".", "..")
                                           for part in (r["path"] or "").split("/")[:-1])]
    rows = [r for r in rows if not _GENERATED_PATH.search(r["path"] or "")]
    seen: set[str] = set()
    out: list[dict[str, Any]] = []
    for r in rows:
        if r["id"] in seen:
            continue
        seen.add(r["id"])
        out.append(r)
    return out


def _similar_pairs(app: App, nodes: list[dict[str, Any]], min_score: float, link, skip: set[int]) -> None:
    """Link symbols to their similar others above ``min_score`` — one undirected Cypher traversal over
    the SIMILAR_TO edges the sync materialized (their scores were computed by Relate's vector index
    search; see ``engine._materialize_similarity``). No embedding leaves the graph here."""
    if min_score > 1:
        return
    first: dict[str, int] = {}
    for i, r in enumerate(nodes):
        if i not in skip:
            first.setdefault(r["id"], i)
    if len(first) < 2:
        return
    # the edges only hold pairs above the store floor; stores synced before v6 have none (e.g. a downloaded
    # corpus that was never re-synced): both cases fall back to scoring the stored embeddings here
    if min_score < queries.SIMILARITY_STORE_MIN_SCORE or not queries.has_similarity_edges(app.db):
        _similar_pairs_embeddings(app, first, min_score, link)
        return
    for p in queries.similar_pairs(app.db, first, min_score):
        ia, ib = first.get(p["src"]), first.get(p["dst"])
        if ia is not None and ib is not None:
            link(ia, ib, "similar", p["score"])


BLOCK = 1024


def _similar_pairs_embeddings(app: App, first: dict[str, int], min_score: float, link) -> None:
    """Fallback without SIMILAR_TO edges: link each symbol to its ``SIMILARITY_NEIGHBORS`` most similar
    others above ``min_score`` (cosine on the stored embeddings, upper triangle, blocks of ``BLOCK`` rows)."""
    try:
        import numpy as np
    except ImportError:  # pragma: no cover - numpy ships with fastembed
        return
    ids = list(first)
    mat = np.zeros((len(ids), app.embedder.dim), dtype=np.float32)
    have = np.zeros(len(ids), dtype=bool)
    pos = {sid: n for n, sid in enumerate(ids)}
    for start in range(0, len(ids), 2000):
        for sid, vec in queries.symbol_embeddings(app.db, ids[start:start + 2000]).items():
            if len(vec) == mat.shape[1]:
                mat[pos[sid]] = vec
                have[pos[sid]] = True
    norms = np.linalg.norm(mat, axis=1, keepdims=True)
    mat /= np.where(norms == 0, 1, norms)
    cos_min = 2 * min_score - 1  # Relate score = (1 + cos) / 2
    n = len(ids)
    for start in range(0, n, BLOCK):
        stop = min(start + BLOCK, n)
        block = mat[start:stop] @ mat[start:].T  # columns: symbols from `start` on (upper triangle)
        for r in range(stop - start):
            if not have[start + r]:
                continue
            row = block[r, r + 1:]
            if row.size == 0:
                continue
            k = min(queries.SIMILARITY_NEIGHBORS, row.size)
            for c in np.argpartition(-row, k - 1)[:k].tolist():
                if row[c] >= cos_min and have[start + r + 1 + c]:
                    link(first[ids[start + r]], first[ids[start + r + 1 + c]], "similar",
                         round((1 + float(row[c])) / 2, 4))
        del block

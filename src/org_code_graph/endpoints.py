"""HTTP endpoint map: who exposes each route and who calls it, across repositories (see parsing/contracts.py)."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from org_code_graph.db import queries
from org_code_graph.parsing.contracts import keys_match, normalize_path

if TYPE_CHECKING:
    from org_code_graph.app import App

MAX_PER_ENDPOINT = 10


def _site(r: dict[str, Any]) -> dict[str, Any]:
    out = {k: r.get(k) for k in ("repo", "path", "qualified_name", "kind", "start_line", "id")}
    if not r.get("is_default"):
        out["branch"] = r.get("branch")
    return out


def trace_endpoint(app: App, query: str | None = None, method: str | None = None, repo: str | None = None,
                   all_branches: bool = False, unmatched: bool = False, limit: int = 50) -> dict[str, Any]:
    """Endpoints with their exposers and consumers.

    ``query``: a path or path fragment (``/api/courses/{id}``, ``courses``); ``method`` filters by HTTP verb;
    ``repo`` keeps endpoints exposed or consumed by that repository; ``all_branches`` includes feature branches
    (default: default branches only); ``unmatched`` lists only client calls no indexed service exposes.
    """
    exposers = queries.endpoint_links(app.db, "EXPOSES", default_only=not all_branches)
    consumers = queries.endpoint_links(app.db, "CONSUMES", default_only=not all_branches)
    q_norm = normalize_path(query) if query and "/" in query else None
    needle = (query or "").lower().strip()
    m = (method or "").upper() or None

    def wanted(key: str) -> bool:
        k_method, k_path = key.split(" ", 1)
        if m and k_method not in (m, "ANY"):
            return False
        if not needle:
            return True
        if q_norm and keys_match(f"{m or 'ANY'} {q_norm}", key):
            return True
        return needle in k_path

    def in_repo(r: dict[str, Any]) -> bool:
        return not repo or repo in (r["repo"], r["repo"].split("/")[-1])

    by_key: dict[str, dict[str, Any]] = {}
    for e in exposers:
        if wanted(e["key"]):
            by_key.setdefault(e["key"], {"key": e["key"], "exposed_by": [], "consumers": []})["exposed_by"].append(e)
    exposed_keys = {e["key"] for e in exposers}
    # one Cypher query matches every exposed key against every consumed endpoint (method compatibility,
    # {} wildcards, base-URL suffixes) over the EXPOSES/CONSUMES edges — the join is the database's
    matched = queries.matching_endpoints(app.db, exposed_keys, "CONSUMES", default_only=not all_branches)
    matched_consumers: dict[str, list[dict[str, Any]]] = {}
    for row in matched:
        matched_consumers.setdefault(row["key"], []).append(row)
    if unmatched:
        served = {row["endpoint_key"] for row in matched}  # consumer endpoint keys some exposer matches
        rows = [c for c in consumers if c["key"] not in served and wanted(c["key"]) and in_repo(c)]
        return {"exposed_endpoints": len(exposed_keys), "count": len(rows),
                "unmatched": [{**_site(c), "calls": c["key"]} for c in rows[:limit]],
                **({"truncated": True} if len(rows) > limit else {})}
    for key, ep in by_key.items():
        for m in matched_consumers.get(key, []):
            ep["consumers"].append({**_site(m), "calls": m["endpoint_key"],
                                    **({"fuzzy": True} if m.get("fuzzy") else {})})
    rows = []
    for key, ep in sorted(by_key.items()):
        if repo and not (any(in_repo(e) for e in ep["exposed_by"]) or any(in_repo(c) for c in ep["consumers"])):
            continue
        cons = sorted(ep["consumers"], key=lambda c: (c.get("fuzzy", False), c["repo"], c["path"]))
        rows.append({"key": key, "exposed_by": [_site(e) for e in ep["exposed_by"][:MAX_PER_ENDPOINT]],
                     "consumers": cons[:MAX_PER_ENDPOINT], "consumer_count": len(cons),
                     "cross_repo": any(c["repo"] not in {e["repo"] for e in ep["exposed_by"]} for c in cons)})
    out: dict[str, Any] = {"count": len(rows), "endpoints": rows[:limit]}
    if len(rows) > limit:
        out["truncated"] = True
    if not exposers and not consumers:
        out["note"] = ("no HTTP endpoints indexed: routes are extracted from index version 4 "
                       "(run `org-code-graph sync --reindex` on older databases)")
    return out

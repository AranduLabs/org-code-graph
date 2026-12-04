"""Terse, line-oriented text rendering of MCP tool results (the default ``format="text"``).

Designed for LLM agents: rows grouped by repository (and file where it helps), repo/path never repeated,
empty fields omitted, full symbol ids kept (agents pass them to get_symbol_source / trace_calls),
author and date only for non-default branches.
"""

from __future__ import annotations

import json
from typing import Any, Callable


def _clean(value: Any, drop_empty: bool = True) -> Any:
    from org_code_graph.mcp.server import prune, to_jsonable  # server imports this module

    return prune(to_jsonable(value)) if drop_empty else to_jsonable(value)

MAX_DESC = 160


def _one_line(text: str | None, limit: int = MAX_DESC) -> str:
    text = " ".join((text or "").split())
    return text[: limit - 1].rstrip() + "…" if len(text) > limit else text


def _lines(start: Any, end: Any) -> str:
    if start is None:
        return ""
    return f"{start}-{end}" if end and end != start else f"{start}"


def _join(*parts: Any) -> str:
    return "  ".join(str(p) for p in parts if p not in (None, "", [], {}))


def _sym(h: dict[str, Any]) -> str:
    """``kind QualifiedName(signature)``."""
    return f"{h.get('kind') or ''} {h.get('qualified_name') or h.get('name') or ''}{h.get('signature') or ''}".strip()


def _branch_label(loc: dict[str, Any]) -> str:
    name = loc.get("branch") or loc.get("name") or "?"
    if loc.get("default") or loc.get("is_default"):
        label = name
    else:
        who = ", ".join(x for x in (loc.get("author"), str(loc.get("updated") or loc.get("updated_at") or "")[:10]) if x)
        label = f"{name} ({who})" if who else name
    if loc.get("status"):
        label += f" {loc['status']}"
    return label


def _error(result: dict[str, Any]) -> str | None:
    if isinstance(result, dict) and result.get("error"):
        return f"error: {result['error']}" + (f"  id={result['id']}" if result.get("id") else "")
    return None


# -- search / overlap -------------------------------------------------------------------
def _hit_lines(h: dict[str, Any]) -> list[str]:
    locs = h.get("locations") or []
    lines = _lines(h.get("start_line"), h.get("end_line"))
    by_path: dict[tuple, list[dict]] = {}
    for loc in locs:
        by_path.setdefault((loc.get("path"), loc.get("start_line")), []).append(loc)
    score = f"{h['score']:.3f}" if isinstance(h.get("score"), (int, float)) else ""
    out = []
    if len(by_path) == 1:
        (path, start), group = next(iter(by_path.items()))
        where = f"{path}:{_lines(start, None) if start else lines}"
        branches = "[" + ",".join(_branch_label(l) for l in group) + "]"
        out.append("  " + _join(score, _sym(h), where, branches, f"id={h['id']}"))
    else:
        out.append("  " + _join(score, _sym(h), f"lines {lines}" if lines else "", f"id={h['id']}"))
        for (path, start), group in by_path.items():
            out.append("        " + _join(f"{path}:{start or h.get('start_line')}",
                                          "[" + ",".join(_branch_label(l) for l in group) + "]"))
    if h.get("more_locations"):
        out.append(f"        +{h['more_locations']} more locations")
    desc = _one_line(h.get("description"))
    if desc:
        out.append(f"        {desc}")
    return out


def render_hits(result: dict[str, Any]) -> str:
    hits = result.get("results") or []
    if not hits:
        return "no overlap found" if "overlap_found" in result else "no matches"
    by_repo: dict[str, list[dict]] = {}
    for h in hits:
        by_repo.setdefault(h.get("repo") or "?", []).append(h)
    out = []
    if "overlap_found" in result:
        out.append(f"possible overlap: {len(hits)} symbol(s) new/modified on other branches")
    for repo, group in by_repo.items():
        out.append(repo)
        for h in group:
            out.extend(_hit_lines(h))
    return "\n".join(out)


# -- repositories / structure --------------------------------------------------------------
def render_repos(result: dict[str, Any]) -> str:
    repos = result.get("repositories") or []
    if not repos:
        return "no repositories"
    out = []
    for r in repos:
        langs = ",".join(f"{l['name']} {round(l['percentage'])}%" for l in (r.get("languages") or [])[:4]
                         if l.get("percentage") is not None)
        branches = f"{r['branches']} branches" if r.get("branches") is not None else ""
        topics = f"topics: {','.join(r['topics'][:8])}" if r.get("topics") else ""
        out.append(_join(r.get("full_name") or r.get("name"), r.get("default_branch"), branches, langs, topics))
        if r.get("description"):
            out.append(f"  {_one_line(r['description'])}")
    return "\n".join(out)


def _structure_symbols(symbols: list[dict[str, Any]], indent: str) -> list[str]:
    out = []
    for s in symbols:
        out.append(f"{indent}{_sym(s)}  :{s.get('line')}")
        if s.get("members"):
            out.extend(_structure_symbols(s["members"], indent + "  "))
    return out


def render_structure(result: dict[str, Any]) -> str:
    branches = ", ".join(b["name"] + "*" if b.get("is_default") else _branch_label(b)
                         for b in result.get("branches") or [])
    out = [_join(f"{result['repo']}@{result['branch']}", f"branches: {branches}" if branches else "")]
    for f in result.get("files") or []:
        syms = f.get("symbols")
        if isinstance(syms, int):
            out.append(_join(f["path"], f.get("language"), f"{syms} symbols" if syms else ""))
            continue
        out.append(_join(f["path"], f.get("language")))
        out.extend(_structure_symbols(syms or [], "  "))
    if result.get("truncated"):
        out.append(f"… truncated: {len(result.get('files') or [])} of {result.get('total_files')} files "
                   "(narrow with path_prefix or raise max_files)")
    return "\n".join(out)


# -- source ----------------------------------------------------------------------------------
def render_source(result: dict[str, Any]) -> str:
    err = _error(result)
    if err:
        return err
    branches = "[" + ",".join(result.get("branches") or []) + "]"
    head = _join(_sym(result), result.get("repo"), f"{result['path']}:{result['lines']}", branches,
                 f"id={result['id']}")
    out = [head]
    if result.get("also_at"):
        out.append(f"also at: {', '.join(result['also_at'])}")
    if result.get("also_in"):
        out.append(f"also in: {', '.join(result['also_in'])}")
    first = int(str(result["lines"]).split("-")[0])
    src = (result.get("source") or "").split("\n")
    width = len(str(first + len(src) - 1))
    out.extend(f"{n:>{width}} {line}" for n, line in enumerate(src, first))
    if result.get("truncated"):
        out.append(f"… {result['truncated']}")
    return "\n".join(out)


# -- call graph --------------------------------------------------------------------------------
def _call_node(node: dict[str, Any], parent_path: str | None) -> str:
    where = f":{_lines(node.get('start_line'), node.get('end_line'))}"
    if node.get("path") != parent_path:
        where = f"{node.get('path')}{where}"
    flags = []
    if node.get("ambiguous"):
        flags.append(f"ambiguous: 1 of {node['ambiguous']} definitions")
    if node.get("seen"):
        flags.append("seen above")
    if node.get("not_expanded"):
        flags.append("not expanded: node cap")
    return _join(_sym(node), where, f"({'; '.join(flags)})" if flags else "", f"id={node['id']}")


def _call_tree(node: dict[str, Any], key: str, arrow: str, indent: str) -> list[str]:
    out = []
    for child in node.get(key) or []:
        out.append(f"{indent}{arrow} {_call_node(child, node.get('path'))}")
        out.extend(_call_tree(child, key, arrow, indent + "   "))
    if key == "callees" and node.get("external"):
        out.append(f"{indent}external: {', '.join(node['external'])}")
    return out


def render_calls(result: dict[str, Any]) -> str:
    err = _error(result)
    if err:
        return err
    root = result["root"]
    out = [_join(f"{result['repo']}@{result['branch']}", f"{result['direction']} depth {result['depth']}",
                 f"{result.get('nodes')} nodes", "truncated (raise max_nodes)" if result.get("truncated") else "")]
    if result.get("warning"):
        out.append(f"warning: {result['warning']}")
    out.append(_join(_sym(root), f"{root['path']}:{_lines(root.get('start_line'), root.get('end_line'))}",
                     f"id={root['id']}"))
    direction = result.get("direction")
    if direction in ("callees", "both"):
        out.append("callees:" if root.get("callees") or root.get("external") else "callees: none")
        out.extend(_call_tree(root, "callees", "->", "  "))
    if direction in ("callers", "both"):
        out.append("callers:" if root.get("callers") else "callers: none")
        out.extend(_call_tree(root, "callers", "<-", "  "))
    return "\n".join(out)


# -- review / consolidation / endpoints --------------------------------------------------------------
_STATUS_MARK = {"added": "+", "modified": "~", "removed": "-", "moved": ">"}


def _loc(path: str | None, start: Any = None, end: Any = None) -> str:
    lines = _lines(start, end)
    return f"{path}:{lines}" if lines else (path or "")


def _id(x: dict[str, Any]) -> str:
    return f"id={x['id']}" if x.get("id") else ""


def render_review(result: dict[str, Any]) -> str:
    counts = result.get("counts") or {}
    summary = ", ".join(f"{counts[k]} {k}" for k in ("added", "modified", "removed", "moved") if counts.get(k))
    sig = f" ({result['signature_changes']} signature)" if result.get("signature_changes") else ""
    out = [_join(f"review {result.get('repo') or '(not indexed)'}", f"{result.get('head')} vs "
                 f"{result.get('base')} (merge-base {result.get('merge_base')})"),
           (f"{result.get('files_changed', 0)} files (+{result.get('lines_added', 0)} -{result.get('lines_deleted', 0)} "
           f"lines, diff ≈{result.get('diff_tokens', 0)} tokens) -> {sum(counts.values())} symbols: "
           f"{summary or 'none'}{sig}")]
    for w in result.get("warnings") or []:
        out.append(f"warning: {w}")
    impact = result.get("impact") or []
    if impact:
        out.append("impact (callers on the default branch):")
        for i in impact:
            n_in = f", {i['callers_in_diff']} updated in diff" if i.get("callers_in_diff") else ""
            out.append(f"  ! {i['qualified_name']} [{i['status']}] {i['risk']}: "
                       f"{i.get('callers_outside_diff', 0)} outside diff{n_in}")
            for c in i.get("callers") or []:
                amb = f" (ambiguous: 1 of {c['ambiguous']})" if c.get("ambiguous") else ""
                amb += " (its file changed, the call stayed)" if c.get("in_diff") else ""
                out.append(f"      <- {c['qualified_name']}  {_loc(c['path'], c.get('start_line'))}{amb}  {_id(c)}")
            if i.get("more_callers"):
                out.append(f"      +{i['more_callers']} more")
    dups = result.get("duplicates") or []
    if dups:
        out.append("duplicates (added code that already exists on a default branch):")
        for d in dups:
            out.append(f"  + {d['qualified_name']}  {_loc(d['path'], d.get('start_line'))}")
            for m in d["matches"]:
                score = "" if m["match"] != "similar" else f" {m['score']:.3f}"
                out.append(f"      = {m['match']}{score}: {m['repo']} {m['qualified_name']}{m.get('signature') or ''}  "
                           f"{_loc(m['path'], m.get('start_line'))}  {_id(m)}")
    overlap = result.get("overlap") or []
    if overlap:
        out.append("overlap (similar work on other branches):")
        for o in overlap:
            out.append(f"  + {o['qualified_name']}  {o['path']}")
            for m in o["matches"]:
                who = ", ".join(x for x in (m.get("author"), m.get("updated_at")) if x)
                out.append(f"      ~ {m['score']:.3f} {m['repo']}@{m['branch']} ({who}) {m.get('status') or ''} "
                           f"{m['qualified_name']}  {m['path']}  {_id(m)}")
    contracts = result.get("contracts") or {}
    if contracts:
        out.append("contracts:")
        for e in contracts.get("exposed") or []:
            risk = f"  ! {e['risk']}" if e.get("risk") else ""
            out.append(f"  exposes {e['key']} [{e['status']}] {e['qualified_name']} {e['path']}{risk}")
            for c in e.get("consumers") or []:
                fuzzy = " (path suffix match)" if c.get("fuzzy") else ""
                br = f"@{c['branch']}" if c.get("branch") else ""
                out.append(f"      <- {c['repo']}{br} {c['qualified_name']}  {_loc(c['path'], c.get('start_line'))}"
                           f"{fuzzy}  {_id(c)}")
            if (e.get("consumer_count") or 0) > len(e.get("consumers") or []):
                out.append(f"      +{e['consumer_count'] - len(e['consumers'])} more consumers")
        for c in contracts.get("consumed") or []:
            sb = c["served_by"]
            out.append(f"  calls {c['key']} from {c['qualified_name']} -> served by {sb['repo']} "
                       f"{sb['qualified_name']}  {sb['path']}  {_id(sb)}")
        for c in contracts.get("consumed_unmatched") or []:
            out.append(f"  calls {c['key']} from {c['qualified_name']} {c['path']}  ! no indexed service exposes it")
        for c in contracts.get("consumed_unverified") or []:
            out.append(f"  calls {c['key']} from {c['qualified_name']} {c['path']}")
    symbols = result.get("symbols") or []
    if symbols:
        out.append("symbols:")
        current = None
        for s in symbols:
            if s["path"] != current:
                current = s["path"]
                out.append(f"  {current}")
            extra = ""
            if s.get("old_signature") is not None:
                extra = f"  was {s['old_signature'] or '()'}"
            if s.get("from_path"):
                extra = f"  from {s['from_path']}"
            if s.get("contract_changed"):
                extra += "  (routes changed)"
            out.append(f"    {_STATUS_MARK.get(s['status'], '?')} {_sym(s)}  :{_lines(s.get('start_line'), s.get('end_line'))}"
                       f"{extra}  {_id(s)}".rstrip())
        if result.get("symbols_truncated"):
            out.append(f"  … {result['symbols_truncated']} more symbols (raise max_symbols)")
    if result.get("files_without_symbol_changes"):
        out.append(f"({result['files_without_symbol_changes']} code files changed only outside functions/classes: "
                   "constants, comments, imports)")
    if result.get("other_files"):
        out.append(f"({result['other_files']} non-code files changed)")
    return "\n".join(out)


def render_clusters(result: dict[str, Any]) -> str:
    clusters = result.get("clusters") or []
    head = (f"{result.get('clusters_found', 0)} duplicate clusters, ≈{result.get('duplicated_lines', 0)} duplicated "
            f"lines ({result.get('symbols_compared', 0)} symbols compared, min_score {result.get('min_score')}, "
            f"min_lines {result.get('min_lines')})")
    out = [head]
    for n, c in enumerate(clusters, 1):
        score = f" ≥{c['min_score']:.3f}" if c.get("match") == "similar" and c.get("min_score") else ""
        out.append(f"#{n} {c['match']}{score}  {c['size']} copies, ≈{c['duplicated_lines']} duplicated lines  "
                   f"-> {c['suggestion']}")
        for m in c["members"]:
            out.append(f"    {m['repo']}  {_sym(m)}  {_loc(m['path'], m.get('start_line'), m.get('end_line'))}  {_id(m)}")
        if c.get("more_members"):
            out.append(f"    +{c['more_members']} more")
    if result.get("truncated"):
        out.append("… more clusters: raise limit or narrow with repo")
    return "\n".join(out)


def _site(x: dict[str, Any]) -> str:
    br = f"@{x['branch']}" if x.get("branch") else ""
    return f"{x['repo']}{br} {x['qualified_name']}  {_loc(x['path'], x.get('start_line'))}  {_id(x)}"


def render_endpoints(result: dict[str, Any]) -> str:
    if "unmatched" in result:
        rows = result.get("unmatched") or []
        if not rows:
            return "every indexed client call matches an exposed endpoint"
        out = [(f"{result.get('count', len(rows))} client call(s) to endpoints no indexed service exposes "
               f"({result.get('exposed_endpoints', 0)} endpoints exposed):")]
        out.extend(f"  {r['calls']}  <- {_site(r)}" for r in rows)
        return "\n".join(out)
    eps = result.get("endpoints") or []
    if not eps:
        return result.get("note") or "no endpoints"
    out = []
    for e in eps:
        tag = "  (cross-repo)" if e.get("cross_repo") else ""
        out.append(f"{e['key']}{tag}")
        for x in e.get("exposed_by") or []:
            out.append(f"  exposed by {_site(x)}")
        for c in e.get("consumers") or []:
            fuzzy = " (path suffix match)" if c.get("fuzzy") else ""
            calls = f" calls {c['calls']}" if c.get("calls") != e["key"] else ""
            out.append(f"  <- {_site(c)}{calls}{fuzzy}")
        if (e.get("consumer_count") or 0) > len(e.get("consumers") or []):
            out.append(f"  +{e['consumer_count'] - len(e['consumers'])} more consumers")
        if not e.get("consumers"):
            out.append("  (no indexed consumers)")
    if result.get("truncated"):
        out.append("… more endpoints: narrow with query, method or repo")
    return "\n".join(out)


# -- generic -----------------------------------------------------------------------------------
def render_rows(result: dict[str, Any]) -> str:
    """run_cypher: tab-separated rows under a header."""
    err = _error(result)
    if err:
        return err
    rows = result.get("rows") or []
    if not rows:
        return "0 rows"
    cols = list(rows[0].keys())
    cell = lambda v: "" if v is None else (v if isinstance(v, str) else json.dumps(v, ensure_ascii=False, default=str))
    out = ["\t".join(cols)]
    out.extend("\t".join(cell(r.get(c)) for c in cols) for r in rows)
    out.append(f"({len(rows)} rows)")
    return "\n".join(out)


def render_kv(result: Any, indent: str = "") -> str:
    """status / trigger_sync: ``key: value`` lines, nested dicts indented."""
    err = _error(result)
    if err:
        return err
    out = []
    for k, v in _clean(result).items():
        if isinstance(v, dict):
            out.append(f"{indent}{k}:")
            out.append(render_kv(v, indent + "  "))
        elif isinstance(v, list):
            out.append(f"{indent}{k}: " + "; ".join(json.dumps(x, ensure_ascii=False, default=str)
                                                     if not isinstance(x, str) else x for x in v))
        else:
            out.append(f"{indent}{k}: {v}")
    return "\n".join(out)


def _guard(fn: Callable[[dict[str, Any]], str], drop_empty: bool = True) -> Callable[[dict[str, Any]], str]:
    def render(result: dict[str, Any]) -> str:
        return _error(result) or fn(_clean(result, drop_empty))
    return render


RENDERERS: dict[str, Callable[[dict[str, Any]], str]] = {
    "discover_repos": _guard(render_repos),
    "find_similar_implementations": _guard(render_hits),
    "check_branch_overlap": _guard(render_hits),
    "get_symbol_source": _guard(render_source),
    "get_repo_structure": _guard(render_structure),
    "trace_calls": _guard(render_calls),
    "review_changes": _guard(render_review),
    "find_consolidation_candidates": _guard(render_clusters),
    "trace_endpoint": _guard(render_endpoints),
    "run_cypher": _guard(render_rows, drop_empty=False),
    "trigger_sync": render_kv,
    "status": render_kv,
}


def render(tool: str, result: Any) -> str:
    return RENDERERS.get(tool, render_kv)(result)

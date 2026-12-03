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
    "run_cypher": _guard(render_rows, drop_empty=False),
    "trigger_sync": render_kv,
    "status": render_kv,
}


def render(tool: str, result: Any) -> str:
    return RENDERERS.get(tool, render_kv)(result)

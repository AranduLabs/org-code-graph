"""Interactive graph views (standalone HTML via neo4j-viz)."""

from __future__ import annotations

import html
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from org_code_graph.db.client import GraphDB

# fixed palette so every view reads the same way
LABEL_STYLE: dict[str, tuple[str, int]] = {
    "Organization": ("#F79767", 50),
    "Repository": ("#4C8EDA", 40),
    "Branch": ("#8DCC93", 30),
    "FileBlob": ("#D9C8AE", 26),
    "Symbol": ("#C990C0", 26),
    "ProgrammingLanguage": ("#57C7E3", 26),
    "Topic": ("#FFC454", 24),
    "Endpoint": ("#F16667", 30),
}
_CAPTION_KEYS = {"Organization": "name", "Repository": "full_name", "Branch": "name", "Symbol": "qualified_name",
                 "ProgrammingLanguage": "name", "Topic": "name", "Endpoint": "key"}
_HIDDEN_PROPS = {"embedding", "body_hash", "shape_hash"}


@dataclass(frozen=True)
class Preset:
    name: str
    title: str
    description: str
    cypher: str
    needs_repo: bool = False


_REPO_FILTER = "($repo IS NULL OR r.id = $repo OR r.full_name = $repo OR r.name = $repo)"

PRESETS: dict[str, Preset] = {p.name: p for p in [
    Preset("org", "Organization overview",
           "Organizations, their repositories and the languages/topics they use (shared nodes = common ground).",
           f"""MATCH (r:Repository) WHERE {_REPO_FILTER}
               OPTIONAL MATCH (o:Organization)-[w:OWNS]->(r)
               OPTIONAL MATCH (r)-[u:USES_LANGUAGE]->(l:ProgrammingLanguage)
               OPTIONAL MATCH (r)-[h:HAS_TOPIC]->(t:Topic)
               RETURN o, w, r, u, l, h, t LIMIT $limit"""),
    Preset("shared", "Repos linked by shared topics & languages",
           "Only topics/languages used by two or more repositories: how repos relate to each other.",
           """MATCH (r1:Repository)-[x]->(n)<-[y]-(r2:Repository)
              WHERE elementId(r1) < elementId(r2) AND (n:Topic OR n:ProgrammingLanguage)
              OPTIONAL MATCH (o1:Organization)-[w1:OWNS]->(r1)
              OPTIONAL MATCH (o2:Organization)-[w2:OWNS]->(r2)
              RETURN r1, x, n, y, r2, o1, w1, o2, w2 LIMIT $limit"""),
    Preset("branches", "Active branches",
           "Every repository with its active branches (authors and dates in the node properties).",
           f"""MATCH (r:Repository)-[hb:HAS_BRANCH]->(b:Branch) WHERE {_REPO_FILTER}
               OPTIONAL MATCH (o:Organization)-[w:OWNS]->(r)
               RETURN o, w, r, hb, b LIMIT $limit"""),
    Preset("wip", "Work in progress on feature branches",
           "Symbols that are new or modified on feature branches (not identical on the default branch; "
           "long-lived branches in overlap.ignore_branches are skipped).",
           f"""MATCH (r:Repository)-[hb:HAS_BRANCH]->(b:Branch)-[c:CONTAINS_FILE]->(f:FileBlob)-[d:DEFINES]->(s:Symbol)
               WHERE NOT b.is_default AND {_REPO_FILTER} AND NONE(p IN $ignore WHERE b.name =~ p)
                 AND NOT EXISTS {{ MATCH (r)-[:HAS_BRANCH]->(m:Branch)-[:CONTAINS_FILE]->(:FileBlob)-[:DEFINES]->(s2:Symbol)
                                  WHERE m.is_default AND s2.body_hash = s.body_hash }}
               OPTIONAL MATCH (o:Organization)-[w:OWNS]->(r)
               RETURN o, w, r, hb, b, c, f, d, s LIMIT $limit"""),
    Preset("repo", "Repository structure",
           "Files and symbols of one branch of a repository (default branch unless --branch).",
           f"""MATCH (r:Repository)-[hb:HAS_BRANCH]->(b:Branch)-[c:CONTAINS_FILE]->(f:FileBlob)
               WHERE {_REPO_FILTER} AND (($branch IS NULL AND b.is_default) OR b.name = $branch)
               OPTIONAL MATCH (f)-[d:DEFINES]->(s:Symbol)
               OPTIONAL MATCH (s)-[co:CHILD_OF]->(p:Symbol)
               RETURN r, hb, b, c, f, d, s, co, p LIMIT $limit""", needs_repo=True),
    Preset("contracts", "HTTP contracts between repositories",
           "Endpoints (red) with the symbols that expose them and the symbols that call them, on default branches: "
           "the edges that cross repositories are the front-end/back-end and service-to-service dependencies.",
           f"""MATCH (s:Symbol)-[x:EXPOSES|CONSUMES]->(e:Endpoint)
               MATCH (r:Repository)-[hb:HAS_BRANCH]->(b:Branch {{is_default:true}})-[c:CONTAINS_FILE]->(f:FileBlob)-[d:DEFINES]->(s)
               WHERE {_REPO_FILTER}
               RETURN r, hb, b, c, f, d, s, x, e LIMIT $limit"""),
    Preset("search", "Where does this live?",
           "Semantic search hits (--text) with their files, branches, repositories and organization.",
           """MATCH (r:Repository)-[hb:HAS_BRANCH]->(b:Branch)-[c:CONTAINS_FILE]->(f:FileBlob)-[d:DEFINES]->(s:Symbol)
              WHERE s.id IN $ids
              OPTIONAL MATCH (o:Organization)-[w:OWNS]->(r)
              RETURN o, w, r, hb, b, c, f, d, s LIMIT $limit"""),
]}


def _clean(props: dict[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in props.items() if k not in _HIDDEN_PROPS}


def build_graph(db: GraphDB, cypher: str, params: dict[str, Any] | None = None):
    """Run ``cypher`` and return a styled ``neo4j_viz.VisualizationGraph``."""
    try:
        from neo4j_viz import Node, Relationship, VisualizationGraph
        from relate.result_graph import collect_graph_entities
    except ImportError as e:  # pragma: no cover
        raise ImportError("visualization needs neo4j-viz: pip install neo4j-viz") from e

    def run(conn):
        rows = [dict(r) for r in conn.execute(cypher, params or {})]
        return collect_graph_entities(rows), len(rows)

    (nodes, rels), n_rows = db.call(run)
    if not nodes:
        raise ValueError("the query returned no graph elements (return nodes/relationships, e.g. RETURN a, r, b)")

    file_paths: dict[Any, str] = {}
    for rel in rels.values():
        if rel.type == "CONTAINS_FILE" and "path" in rel.properties:
            file_paths.setdefault(rel.end_node, rel.properties["path"])

    viz_nodes = []
    for node in nodes.values():
        label = next((l for l in node.labels if l in LABEL_STYLE), node.labels[0] if node.labels else "")
        props = _clean(dict(node.properties))
        if label == "FileBlob":
            caption = file_paths.get(node.id) or f"{props.get('language') or 'file'} {props.get('sha', '')[:7]}"
        elif label == "Branch":
            caption = props.get("name", "") + ("" if props.get("is_default") else f" ({props.get('author', '?')})")
        else:
            caption = str(props.get(_CAPTION_KEYS.get(label, "name")) or props.get("name") or label)
        color, size = LABEL_STYLE.get(label, ("#A5ABB6", 16))
        viz_nodes.append(Node(id=node.id, caption=caption, color=color, size=size,
                              properties={"label": label, **props}))
    viz_rels = [Relationship(id=r.id, source=r.start_node, target=r.end_node, caption=r.type,
                             properties={"type": r.type, **_clean(dict(r.properties))})
                for r in rels.values() if r.start_node in nodes and r.end_node in nodes]
    vg = VisualizationGraph(nodes=viz_nodes, relationships=viz_rels)
    vg.row_count = n_rows  # lets callers detect a result cut by LIMIT
    return vg


def render_page(vg, title: str, subtitle: str = "") -> str:
    """Standalone HTML page with a small header and a color legend."""
    body = vg.render(width="100%", height="calc(100vh - 96px)", fit=True).data
    present = {n.properties.get("label") for n in vg.nodes}
    legend = "".join(
        f'<span class="item"><span class="dot" style="background:{c}"></span>{html.escape(l)}</span>'
        for l, (c, _) in LABEL_STYLE.items() if l in present)
    stats = f"{len(vg.nodes)} nodes · {len(vg.relationships)} relationships"
    return f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>{html.escape(title)} · org-code-graph</title>
<style>
  :root {{ color-scheme: light dark; --bg:#fff; --fg:#1d2433; --muted:#667085; --line:#e4e7ec; }}
  @media (prefers-color-scheme: dark) {{ :root {{ --bg:#111418; --fg:#e6e9ef; --muted:#98a2b3; --line:#2a2f37; }} }}
  body {{ margin:0; background:var(--bg); color:var(--fg); font:14px/1.4 system-ui,-apple-system,sans-serif; }}
  header {{ padding:12px 16px; border-bottom:1px solid var(--line); }}
  h1 {{ font-size:16px; margin:0 0 2px; }} .sub {{ color:var(--muted); font-size:13px; }}
  .legend {{ margin-top:6px; display:flex; flex-wrap:wrap; gap:12px; font-size:12px; color:var(--muted); }}
  .dot {{ display:inline-block; width:10px; height:10px; border-radius:50%; margin-right:5px; vertical-align:-1px; }}
</style></head><body>
<header><h1>{html.escape(title)}</h1>
<div class="sub">{html.escape(subtitle)} — {stats}</div>
<div class="legend">{legend}</div></header>
{body}
</body></html>"""


def write_view(db: GraphDB, out: str | Path, preset: str | None = None, cypher: str | None = None,
               params: dict[str, Any] | None = None, title: str | None = None) -> tuple[Path, Any]:
    if cypher is None:
        if preset not in PRESETS:
            raise KeyError(f"unknown view {preset!r}; choose one of: {', '.join(PRESETS)}")
        p = PRESETS[preset]
        cypher, title, subtitle = p.cypher, title or p.title, p.description
    else:
        title, subtitle = title or "Custom query", cypher.strip().splitlines()[0][:120]
    params = {"repo": None, "branch": None, "limit": 500, "ids": [], "ignore": [], **(params or {})}
    vg = build_graph(db, cypher, params)
    out = Path(out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(render_page(vg, title, subtitle), encoding="utf-8")
    return out, vg

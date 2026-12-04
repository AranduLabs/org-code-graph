"""Measure what org-code-graph saves an agent: tokens per task and retrieval quality, on YOUR indexed org.

    python scripts/benchmark_tokens.py -c org-code-graph.yaml                 # 30 sampled lookup tasks + branches
    python scripts/benchmark_tokens.py -c org-code-graph.yaml --auto 100 --reviews 10 --out bench.md
    python scripts/benchmark_tokens.py -c org-code-graph.yaml --tasks tasks.yaml

Two kinds of task:

* **lookup** ("find the code that does X, show it and who uses it"). Sampled from documented functions of the
  default branches (the first sentence of the docstring is the query and that function is the expected answer),
  or given in ``--tasks`` (``- {query: "retry a failed charge", expect: retry_failed_charge}``).
  *With the tool*: ``find_similar_implementations`` (top 5) + ``get_symbol_source`` + ``trace_calls`` (both
  directions, depth 1), text format. *Without*: the agent reads the whole file that defines the answer plus the
  files of its callers, which assumes a perfect grep (a lower bound on what it really reads).
  Also reports recall@1 / recall@5 / MRR of the semantic search.
* **review** ("what does this branch change and what does it break?"): ``git diff`` of the branch vs its merge-base
  against the text of ``review_changes``.

Tokens are estimated as characters / 4 (``tiktoken``'s cl100k is used when installed). Sampled queries come from
docstrings that are part of the embedded text, so recall here is an upper bound for undocumented code.
"""

from __future__ import annotations

import argparse
import random
import re
import statistics
import sys
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from org_code_graph.app import open_app
from org_code_graph.config import load_config
from org_code_graph.db import queries
from org_code_graph.mcp.render import render
from org_code_graph.mcp.server import OrgCodeGraphTools


def make_counter():
    try:
        import tiktoken

        enc = tiktoken.get_encoding("cl100k_base")
        return lambda text: len(enc.encode(text)), "tiktoken cl100k"
    except Exception:  # noqa: BLE001
        return lambda text: len(text) // 4, "chars/4"


def first_sentence(text: str) -> str:
    # C# XML docs: <see cref="X"/> -> X, drop <summary>/<c>/... tags
    text = re.sub(r"""<(?:see|seealso|paramref|typeparamref)\s+(?:cref|name)="([^"]+)"\s*/>""", r"\1", text)
    text = re.sub(r"</?[a-zA-Z][^>]*>", " ", text)
    text = " ".join(text.split())
    for sep in (". ", "\n"):
        if sep in text:
            text = text.split(sep, 1)[0]
    return text.strip().rstrip(".")


def sample_tasks(app, n: int, seed: int) -> list[dict[str, Any]]:
    rows = app.db.query(
        "MATCH (r:Repository)-[:HAS_BRANCH]->(:Branch {is_default:true})-[c:CONTAINS_FILE]->(f:FileBlob)"
        "-[:DEFINES]->(s:Symbol) WHERE s.kind IN ['function','method'] AND size(s.description) >= 25 "
        "AND s.end_line - s.start_line >= 4 "
        "RETURN DISTINCT s.id AS id, s.qualified_name AS qualified_name, s.description AS description, "
        "r.full_name AS repo, c.path AS path")
    rows = [r for r in rows if not queries.is_test_path(r["path"]) and len(first_sentence(r["description"])) >= 20]
    random.Random(seed).shuffle(rows)
    seen, tasks = set(), []
    for r in rows:
        key = (r["repo"], r["qualified_name"])
        if key in seen:
            continue
        seen.add(key)
        tasks.append({"query": first_sentence(r["description"]), "expect": r["qualified_name"], "repo": r["repo"]})
        if len(tasks) >= n:
            break
    return tasks


def file_sizes(app, repo: str, paths: set[str]) -> int:
    if not paths:
        return 0
    rows = app.db.query(
        "MATCH (r:Repository)-[:HAS_BRANCH]->(:Branch {is_default:true})-[c:CONTAINS_FILE]->(f:FileBlob) "
        "WHERE r.full_name = $repo AND c.path IN $paths RETURN sum(f.size) AS n", {"repo": repo, "paths": list(paths)})
    return int(rows[0]["n"] or 0) if rows else 0


def run_lookup(app, tools, count, task: dict[str, Any]) -> dict[str, Any]:
    res = tools.find_similar_implementations(task["query"], top_k=10)
    hits = res["results"]
    rank = None
    for i, h in enumerate(hits, 1):
        if task.get("expect") and task["expect"] in (h.get("qualified_name"), h["name"]) \
                and (not task.get("repo") or h["repo"] == task["repo"]):
            rank = i
            break
    top5 = dict(res, results=hits[:5])
    target = hits[rank - 1] if rank else (hits[0] if hits else None)
    tool_text = render("find_similar_implementations", top5)
    baseline_chars = 0
    if target:
        src = tools.get_symbol_source(target["id"])
        calls = tools.trace_calls(target["id"], direction="both", depth=1)
        tool_text += "\n" + render("get_symbol_source", src) + "\n" + render("trace_calls", calls)
        loc = target["locations"][0]
        paths = {loc["path"]} | {c.get("path") for c in (calls.get("root") or {}).get("callers") or [] if c.get("path")}
        baseline_chars = file_sizes(app, target["repo"], paths)
    return {"kind": "lookup", "task": task["query"][:70], "rank": rank, "graded": bool(task.get("expect")), "tool_tokens": count(tool_text),
            "baseline_tokens": baseline_chars // 4}


def run_review(app, count, repo: str, branch: str) -> dict[str, Any] | None:
    out = app.review_changes(repo=repo, branch=branch)
    if "error" in out or not out.get("diff_tokens"):
        return None
    return {"kind": "review", "task": f"{repo}@{branch}", "tool_tokens": count(render("review_changes", out)),
            "baseline_tokens": out["diff_tokens"], "symbols": len(out.get("symbols") or []),
            "files": out.get("files_changed")}


def review_targets(app, n: int) -> list[tuple[str, str]]:
    rows = app.db.query("MATCH (r:Repository)-[:HAS_BRANCH]->(b:Branch) WHERE NOT b.is_default "
                        "RETURN r.full_name AS repo, b.name AS branch, b.updated_at AS t ORDER BY t DESC")
    ignore = queries.branch_globs_to_regex(app.cfg.overlap_ignore_branches)
    import re

    rows = [r for r in rows if not any(re.match(p, r["branch"]) for p in ignore)]
    return [(r["repo"], r["branch"]) for r in rows[:n]]


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("-c", "--config", default="org-code-graph.yaml")
    ap.add_argument("--auto", type=int, default=30, help="sampled lookup tasks (0 = none)")
    ap.add_argument("--tasks", help="YAML list of {query, expect?, repo?}")
    ap.add_argument("--reviews", type=int, default=5, help="most recent feature branches to review (0 = none)")
    ap.add_argument("--seed", type=int, default=7)
    ap.add_argument("--out", help="also write the markdown report here")
    args = ap.parse_args()

    count, counter_name = make_counter()
    app = open_app(load_config(args.config), read_only=True)
    tools = OrgCodeGraphTools(app)
    tasks = sample_tasks(app, args.auto, args.seed) if args.auto else []
    if args.tasks:
        import yaml

        tasks += [t if isinstance(t, dict) else {"query": str(t)} for t in yaml.safe_load(Path(args.tasks).read_text())]
    results = [run_lookup(app, tools, count, t) for t in tasks]
    for repo, branch in review_targets(app, args.reviews) if args.reviews else []:
        r = run_review(app, count, repo, branch)
        if r:
            results.append(r)
    app.close()

    lines = ["# org-code-graph token benchmark\n", f"tokens: {counter_name}\n"]
    lookups = [r for r in results if r["kind"] == "lookup"]
    if lookups:
        ranks = [r["rank"] for r in lookups if r["graded"]]
        n = len(lookups)
        g = len(ranks) or 1
        r1 = sum(1 for x in ranks if x == 1) / g
        r5 = sum(1 for x in ranks if x and x <= 5) / g
        mrr = sum(1 / x for x in ranks if x) / g
        tool = sum(r["tool_tokens"] for r in lookups)
        base = sum(r["baseline_tokens"] for r in lookups)
        lines += ["## Lookup: find it, read it, see who uses it\n",
                  f"{n} tasks ({len(ranks)} with an expected answer) · recall@1 {r1:.0%} · recall@5 {r5:.0%} · MRR {mrr:.2f}\n",
                  (f"tokens with org-code-graph: {tool:,} (median {statistics.median(r['tool_tokens'] for r in lookups):,.0f}"
                  f"/task) · reading whole files: {base:,} · **{(1 - tool / base) if base else 0:.0%} saved**\n"),
                  "| task | rank | tool tokens | whole-file tokens |", "|---|---:|---:|---:|"]
        lines += [f"| {r['task']} | {r['rank'] or '-'} | {r['tool_tokens']:,} | {r['baseline_tokens']:,} |" for r in lookups]
        lines.append("")
    reviews = [r for r in results if r["kind"] == "review"]
    if reviews:
        tool = sum(r["tool_tokens"] for r in reviews)
        base = sum(r["baseline_tokens"] for r in reviews)
        lines += ["## Review: what does this branch change and break?\n",
                  (f"{len(reviews)} branches · review_changes: {tool:,} tokens · git diff: {base:,} tokens · "
                  f"**{(1 - tool / base) if base else 0:.0%} saved**\n"),
                  "| branch | files | symbols | review tokens | diff tokens |", "|---|---:|---:|---:|---:|"]
        lines += [f"| {r['task']} | {r['files']} | {r['symbols']} | {r['tool_tokens']:,} | {r['baseline_tokens']:,} |"
                  for r in reviews]
    report = "\n".join(lines)
    print(report)
    if args.out:
        Path(args.out).write_text(report + "\n")


if __name__ == "__main__":
    main()

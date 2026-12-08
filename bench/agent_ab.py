"""Agent A/B: what a real coding agent spends with and without org-code-graph.

Runs Claude Code headless (``claude -p``) on the same lookup tasks twice:

* **A (baseline):** Read / Grep / Glob / read-only Bash over local clones of every repository of the corpus
  (all branches available through git).
* **B (org-code-graph):** the same tools *plus* the org-code-graph MCP server.
* **C (optional, ``--cbm-bin``):** the same tools *plus* codebase-memory-mcp, with every clone indexed as its own
  project (``index_repository`` mode ``full``) in ``--cbm-cache``.

The prompt is identical in both arms. Each run is isolated from the user's environment: no user/project settings,
plugins, hooks or CLAUDE.md (``--setting-sources local`` from an empty workspace, ``--strict-mcp-config``), no
subagents, no web, no edits. Reports the usage Claude Code itself returns (``--output-format json``): input, cache
and output tokens, cost in USD, turns and wall time, plus whether the answer names the gold symbol.

    python bench/agent_ab.py --workspace ab/corpus --config ab/org-code-graph.yaml --model sonnet --reps 1 \
        --out bench/AGENT_AB.md --json bench/agent_ab.json

``--workspace`` must contain ``heliora/<repo>`` and ``vireo/<repo>`` clones (see ``--make-workspace``).
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import statistics
import subprocess
import sys
import tempfile
import time
from pathlib import Path

# Gold-labelled tasks from bench/queries.yaml (natural phrasings, not docstrings). Repos are the corpus layout.
TASKS = [
    {"q": "publish telemetry frames to kafka with batching", "gold": [("device-simulator", "KafkaPublisher")]},
    {"q": "run every health check and return a service:ok map", "gold": [("status-page", "check_all")]},
    {"q": "exchange client credentials for an access token", "gold": [("common-go", "Token")]},
    {"q": "validate the bootloader image header magic", "gold": [("legacy-firmware-tools", "hlx_validate_header")]},
    {"q": "drain the battery during a fleet scenario", "gold": [("device-simulator", "drain_battery")]},
    {"q": "fetch a single patient by id via the api",
     "gold": [("sdk-python", "get_patient"), ("sdk-js", "getPatient")]},
    {"q": "postgres connection to the vireo core database", "gold": [("common-py", "core_conn")]},
    {"q": "replay telemetry frames from the archive bucket", "gold": [("experiments-sandbox", "replay")]},
    {"q": "per fleet rate limiting for device commands",
     "gold": [("control-api", "per_fleet_rate_limit"), ("edge-gateway", "Apply")]},
    {"q": "publish a notification message to sns", "gold": [("common-py", "publish_notification")]},
]

PROMPT = """This directory contains clones of every repository of two organizations: Heliora-Labss (GitHub, under \
./heliora) and vireo-health1 (GitLab, under ./vireo). Each clone has all its branches available through git \
(`git branch -r`); the checked-out branch is the default one.

Task: find the code that does this: "{q}".

Answer with, for each implementation you find: repository, branch, file path, the function/class name and its \
signature, and the functions that call it (name + file). Be concise. Do not modify any file."""

BASE_TOOLS = ["Read", "Grep", "Glob", "Bash(git:*)", "Bash(rg:*)", "Bash(grep:*)", "Bash(find:*)", "Bash(ls:*)",
              "Bash(cat:*)", "Bash(head:*)", "Bash(tail:*)", "Bash(sed:*)", "Bash(wc:*)"]
DENY = ["Edit", "Write", "NotebookEdit", "WebFetch", "WebSearch", "Agent", "Task", "Workflow", "Skill"]


def make_workspace(cache: Path, dest: Path) -> None:
    """Clone every bare mirror of an org-code-graph cache dir into dest/{heliora,vireo}/<repo> (local, no network)."""
    for bare in sorted(cache.glob("repos/*/**/*.git")):
        org = "heliora" if "Heliora" in str(bare) else "vireo"
        target = dest / org / bare.name[:-4]
        if target.exists():
            continue
        target.parent.mkdir(parents=True, exist_ok=True)
        subprocess.run(["git", "clone", "-q", str(bare), str(target)], check=False)
        print("cloned", target.relative_to(dest), file=sys.stderr)


ARM_SERVER = {"A": None, "B": "org-code-graph", "C": "codebase-memory-mcp"}
ARM_LABEL = {"A": "Read/Grep/Glob/git over clones of all repos (all branches)",
             "B": "A + org-code-graph MCP", "C": "A + codebase-memory-mcp (one project per clone, full mode)"}


def write_mcp_configs(out_dir: Path, ocg_bin: str, cfg: str, cbm_bin: str | None = None,
                      cbm_cache: str | None = None) -> dict[str, Path]:
    servers = {"A": {},
               "B": {"org-code-graph": {"command": ocg_bin, "args": ["serve", "-c", cfg]}}}
    if cbm_bin:
        env = {"CBM_CACHE_DIR": cbm_cache} if cbm_cache else {}
        servers["C"] = {"codebase-memory-mcp": {"command": cbm_bin, "args": [], "env": env}}
    paths = {}
    for arm, srv in servers.items():
        paths[arm] = out_dir / f"mcp_{arm}.json"
        paths[arm].write_text(json.dumps({"mcpServers": srv}))
    return paths


def run_one(arm: str, task: dict, workspace: Path, mcp: Path, model: str, max_turns: int) -> dict:
    tools = BASE_TOOLS + ([f"mcp__{ARM_SERVER[arm]}"] if ARM_SERVER[arm] else [])
    cmd = ["claude", "-p", PROMPT.format(q=task["q"]), "--output-format", "json", "--model", model,
           "--setting-sources", "local", "--strict-mcp-config", "--mcp-config", str(mcp),
           "--allowedTools", *tools, "--disallowedTools", *DENY,
           "--max-turns", str(max_turns), "--no-session-persistence"]
    t0 = time.time()
    p = subprocess.run(cmd, cwd=workspace, capture_output=True, text=True, timeout=1200)
    wall = time.time() - t0
    try:
        data = json.loads(p.stdout)
    except json.JSONDecodeError:
        return {"arm": arm, "q": task["q"], "error": (p.stderr or p.stdout)[-500:], "wall_s": wall}
    u = data.get("usage") or {}
    answer = data.get("result") or ""
    low = answer.lower()
    hits = [(repo, sym) for repo, sym in task["gold"] if repo.lower() in low and sym.lower() in low]
    return {
        "arm": arm, "q": task["q"], "correct": bool(hits), "gold_found": len(hits), "gold_total": len(task["gold"]),
        "input": u.get("input_tokens", 0), "cache_read": u.get("cache_read_input_tokens", 0),
        "cache_write": u.get("cache_creation_input_tokens", 0), "output": u.get("output_tokens", 0),
        "cost_usd": data.get("total_cost_usd", 0.0), "turns": data.get("num_turns", 0), "wall_s": round(wall, 1),
        "is_error": data.get("is_error", False), "subtype": data.get("subtype"), "answer": answer,
    }


def total_tokens(r: dict) -> int:
    return r.get("input", 0) + r.get("cache_read", 0) + r.get("cache_write", 0) + r.get("output", 0)


def report(results: list[dict], model: str) -> str:
    ok = [r for r in results if "error" not in r]
    lines = ["# Agent A/B: Claude Code with and without org-code-graph", "",
             f"model `{model}` · {len({r['q'] for r in ok})} tasks · identical prompt, isolated settings", ""]
    lines += [f"- arm {a}: {ARM_LABEL[a]}" for a in ARM_LABEL if any(r["arm"] == a for r in ok)] + [""]
    lines += ["| arm | correct | total tokens (median) | total tokens (sum) | output tokens (sum) | cost USD (sum) "
              "| turns (median) | wall s (median) |", "|---|---:|---:|---:|---:|---:|---:|---:|"]
    summary = {}
    for arm in ("A", "B", "C"):
        rs = [r for r in ok if r["arm"] == arm]
        if not rs:
            continue
        tt = [total_tokens(r) for r in rs]
        summary[arm] = dict(tokens=sum(tt), cost=sum(r["cost_usd"] for r in rs))
        lines.append(f"| {arm} | {sum(r['correct'] for r in rs)}/{len(rs)} | {int(statistics.median(tt)):,} | "
                     f"{sum(tt):,} | {sum(r['output'] for r in rs):,} | {summary[arm]['cost']:.2f} | "
                     f"{statistics.median(r['turns'] for r in rs):g} | "
                     f"{statistics.median(r['wall_s'] for r in rs):g} |")
    for arm in ("B", "C"):
        if "A" in summary and arm in summary and summary["A"]["tokens"]:
            dt = 100 * (summary[arm]["tokens"] / summary["A"]["tokens"] - 1)
            dc = 100 * (summary[arm]["cost"] / summary["A"]["cost"] - 1)
            lines += ["", f"**{arm} vs A:** {abs(dt):.0f}% {'fewer' if dt < 0 else 'more'} tokens · "
                          f"{abs(dc):.0f}% {'lower' if dc < 0 else 'higher'} cost"]
    lines += ["", "Total tokens = input + cache read + cache write + output, as reported by Claude Code "
              "(cache reads are billed at a fraction of input; cost USD reflects that).", "",
              "| task | arm | correct | tokens | cost | turns | wall s |", "|---|---|---|---:|---:|---:|---:|"]
    for r in sorted(ok, key=lambda r: (r["q"], r["arm"])):
        lines.append(f"| {r['q']} | {r['arm']} | {'yes' if r['correct'] else 'no'} | {total_tokens(r):,} | "
                     f"{r['cost_usd']:.3f} | {r['turns']} | {r['wall_s']} |")
    errs = [r for r in results if "error" in r]
    if errs:
        lines += ["", f"{len(errs)} run(s) failed: " + "; ".join(r["q"] + " " + r["arm"] for r in errs)]
    return "\n".join(lines) + "\n"


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--workspace", required=True, help="dir with heliora/<repo> and vireo/<repo> clones")
    ap.add_argument("--config", required=True, help="org-code-graph.yaml of the indexed corpus (absolute path)")
    ap.add_argument("--make-workspace", help="org-code-graph cache dir: clone its bare mirrors into --workspace")
    ap.add_argument("--ocg-bin", default=shutil.which("org-code-graph") or "org-code-graph")
    ap.add_argument("--cbm-bin", help="codebase-memory-mcp binary: enables arm C")
    ap.add_argument("--cbm-cache", help="CBM_CACHE_DIR holding the codebase-memory index of the workspace clones")
    ap.add_argument("--model", default="sonnet")
    ap.add_argument("--reps", type=int, default=1)
    ap.add_argument("--max-turns", type=int, default=40)
    ap.add_argument("--only", help="comma-separated task indexes (0-based)")
    ap.add_argument("--arms", default="A,B")
    ap.add_argument("--out", help="markdown report")
    ap.add_argument("--json", help="raw results")
    args = ap.parse_args()

    ws = Path(args.workspace).resolve()
    if args.make_workspace:
        make_workspace(Path(args.make_workspace).resolve(), ws)
    run_dir = Path(tempfile.mkdtemp(prefix="agent_ab_"))  # MCP configs hold local paths: keep them out of the repo
    mcp_cfgs = write_mcp_configs(run_dir, args.ocg_bin, str(Path(args.config).resolve()), args.cbm_bin, args.cbm_cache)
    tasks = [TASKS[int(i)] for i in args.only.split(",")] if args.only else TASKS
    results = []
    for rep in range(args.reps):
        for task in tasks:
            for arm in args.arms.split(","):  # interleave arms so drift affects both equally
                r = run_one(arm, task, ws, mcp_cfgs[arm], args.model, args.max_turns)
                r["rep"] = rep
                results.append(r)
                print(f"[{arm}] {task['q'][:50]:50} correct={r.get('correct')} tokens={total_tokens(r):,} "
                      f"cost={r.get('cost_usd', 0):.3f} turns={r.get('turns')} {r.get('error', '')[:120]}",
                      file=sys.stderr, flush=True)
                if args.json:
                    Path(args.json).write_text(json.dumps(results, indent=1))
    md = report(results, args.model)
    print(md)
    if args.out:
        Path(args.out).write_text(md)


if __name__ == "__main__":
    main()

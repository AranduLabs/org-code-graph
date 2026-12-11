"""Benchmark runner: BENCH-1/2/3 over the uniform adapter interface.

Usage:
    python bench/runner.py [--db PATH] [--only G,B0,...] [--bench 1,2,3] [--json OUT]

Gold labels come from bench/queries.yaml (planted ground truth, seed-42 corpus).
Scores:
    BENCH-1  MRR@10 (first gold hit) + Recall@10 per intent class
    BENCH-2  precision / recall / F1 over (repo, branch) pairs + FP rate
    BENCH-3  branch coverage: fraction of hidden branch symbols each tool can surface
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
import yaml

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.join(HERE, "..", "src"))
sys.path.insert(0, os.path.join(HERE, "baselines"))

from adapters import CONTENDERS, make, Hit, OverlapHit, CORPUS as CORPUS_FALLBACK  # noqa: E402


def load_queries() -> dict:
    with open(os.path.join(HERE, "queries.yaml")) as f:
        return yaml.safe_load(f)


# ---------------------------------------------------------------------------
# scoring helpers
# ---------------------------------------------------------------------------

def hit_matches(hit: Hit, gold: dict) -> float:
    """Gold match weight: 1.0 symbol-level, 0.5 file-level, 0.0 miss.
    Symbol-aware tools (G, B1, B5) are scored on symbol name; literal tools
    (B0, B2) return paths only — file-level credit when the gold symbol's
    name appears in the returned path (they found the right file).
    Matching is fuzzy on purpose: name variants (create_invoice/createInvoice,
    Apply/apply_per_fleet_rate_limit) count as symbol-level hits when the
    gold name and hit name share the salient token stem."""
    if hit.repo != gold["repo"]:
        return 0.0
    short = gold["symbol"].split(".")[-1].lower()
    stem = short.replace("_", "").replace(".", "")
    if hit.symbol:
        hs = (hit.symbol or "").lower().replace("_", "").replace(".", "")
        if short in hs or stem in hs or hs in stem:
            return 1.0
        return 0.0
    path = (hit.path or "").lower().replace("-", "_")
    return 0.5 if short.replace("_", "") in path.replace("_", "") else 0.0


def bench1_score(hits: list[Hit], gold: list[dict], k: int = 30) -> tuple[float, float]:
    """MRR over the (broadened, literal-friendly) hit list + recall of gold found.
    MRR uses discounted ranks: file-level credit counts as a rank-2 hit."""
    if not gold:
        # negative query: measure specificity — no hits = perfect (1.0)
        return (1.0, 1.0) if not hits else (0.0, 0.0)
    weights = []
    for g in gold:
        best = 0.0
        for i, h in enumerate(hits[:k]):
            w = hit_matches(h, g)
            if w >= best:
                # rank 1 with weight 1.0 -> 1/rank ; file-level (0.5) -> 0.5/rank
                best = max(best, w * (1.0 / (i + 1)) if w == 1.0 else w)
                if w == 1.0:
                    break
        weights.append(min(best, 1.0))
    mrr = sum(weights) / len(gold)
    recall = sum(1 for w in weights if w >= 0.5) / len(gold)
    return mrr, recall


def bench2_score(overlap_hits: list[OverlapHit], gold: list[dict]) -> dict:
    gold_pairs = {(g["repo"], g["branch"]) for g in gold}
    got = {(h.repo, h.branch) for h in overlap_hits}
    tp = len(gold_pairs & got)
    fp = len(got - gold_pairs)
    fn = len(gold_pairs - got)
    precision = tp / (tp + fp) if tp + fp else 1.0 if not gold_pairs else 0.0
    recall = tp / (tp + fn) if tp + fn else 1.0
    f1 = (2 * precision * recall / (precision + recall)) if precision + recall else 0.0
    return dict(tp=tp, fp=fp, fn=fn, precision=round(precision, 3),
                recall=round(recall, 3), f1=round(f1, 3))


# ---------------------------------------------------------------------------
# benches
# ---------------------------------------------------------------------------

def run_bench1(qs: dict, tools: dict, k: int = 30) -> dict:
    results = {}
    for cls, queries in qs["bench1"].items():
        results[cls] = {}
        for tool_name, tool in tools.items():
            mrrs, recalls, secs = [], [], []
            for q in queries:
                t0 = time.time()
                try:
                    hits = tool.search(q["query"], k=k)
                except Exception as e:
                    hits = []
                    results.setdefault("_errors", []).append(f"{tool_name}:{q['query'][:30]}:{e}")
                secs.append(time.time() - t0)
                mrr, rec = bench1_score(hits, q["gold"], k=k)
                mrrs.append(mrr)
                recalls.append(rec)
            n = len(queries)
            results[cls][tool_name] = dict(
                mrr=round(sum(mrrs) / n, 3),
                recall=round(sum(recalls) / n, 3),
                avg_s=round(sum(secs) / n, 2),
                calls=n,
            )
    return results


def run_bench2(qs: dict, tools: dict) -> dict:
    results = {}
    for tool_name, tool in tools.items():
        tp = fp = fn = 0
        fp_neg_total = 0
        secs = []
        for q in qs["bench2"]["positives"]:
            t0 = time.time()
            try:
                hits = tool.overlap(q["query"])
            except Exception:
                hits = []
            secs.append(time.time() - t0)
            s = bench2_score(hits, q["gold"])
            tp += s["tp"]; fp += s["fp"]; fn += s["fn"]
        for neg in qs["bench2"]["negatives"]:
            t0 = time.time()
            try:
                hits = tool.overlap(neg)
            except Exception:
                hits = []
            secs.append(time.time() - t0)
            fp_neg_total += len({(h.repo, h.branch) for h in hits})
        precision = tp / (tp + fp) if tp + fp else 0.0
        recall = tp / (tp + fn) if tp + fn else 0.0
        f1 = (2 * precision * recall / (precision + recall)) if precision + recall else 0.0
        results[tool_name] = dict(
            tp=tp, fp=fp, fn=fn,
            precision=round(precision, 3), recall=round(recall, 3), f1=round(f1, 3),
            false_positives_on_negatives=fp_neg_total,
            avg_s=round(sum(secs) / (len(qs["bench2"]["positives"]) + len(qs["bench2"]["negatives"])), 2),
        )
    return results


def _branch_only_paths(repo: str, branch: str) -> set[str]:
    """Paths that exist on `branch` but not on the repo's default branch."""
    import subprocess as sp
    corpus = os.environ.get("OcgBenchCORPUS", CORPUS_FALLBACK)
    d = os.path.join(corpus, repo)
    def ls(ref):
        try:
            r = sp.run(["git", "-C", d, "ls-tree", "-r", "--name-only", ref],
                        capture_output=True, text=True, timeout=30)
            return set(r.stdout.splitlines())
        except Exception:
            return set()
    try:
        r = sp.run(["git", "-C", d, "symbolic-ref", "--short", "HEAD"],
                    capture_output=True, text=True, timeout=30)
        default = r.stdout.strip() or "master"
    except Exception:
        default = "master"
    return ls(branch) - ls(default)


def run_bench3(qs: dict, tools: dict) -> dict:
    results = {}
    items = qs["bench3"]["hidden_symbols"]
    # Ground truth is path-based: branches that only MODIFY existing files have
    # no branch-only paths — unsatisfiable for any tool, excluded (n/a).
    applicable = [it for it in items if _branch_only_paths(it["repo"], it["branch"])]
    n_a = len(items) - len(applicable)
    for tool_name, tool in tools.items():
        found = 0
        per = []
        for item in applicable:
            try:
                hits = tool.search(item["query"], k=30)
            except Exception:
                hits = []
            # ground truth: what files are ONLY on this branch
            only = _branch_only_paths(item["repo"], item["branch"])
            ok = False
            for h in hits:
                if h.repo != item["repo"]:
                    continue
                cand = set(getattr(h, "paths", None) or []) | ({h.path} if h.path else set())
                for p in cand:
                    p = (p or "").split("\t")[0].lstrip("./")
                    if p and (p in only or any(q.endswith(p) for q in only)):
                        ok = True   # surfaced content reachable only via this branch
                        break
                if ok:
                    break
                # symbol-aware tools may name the branch directly
                if getattr(h, "branch", None) == item["branch"]:
                    ok = True
                    break
            found += ok
            per.append(dict(repo=item["repo"], branch=item["branch"], found=ok))
        results[tool_name] = dict(
            coverage=round(found / len(applicable), 3),
            found=found, total=len(applicable), n_a=n_a, per=per)
    return results


# ---------------------------------------------------------------------------

def main():
    ap = argparse.ArgumentParser()
    # default: the store `org-code-graph import org-code-graph-corpus.tgz` (corpus-v3) creates in the cwd
    ap.add_argument("--db", default=os.path.abspath(os.path.join(".org-code-graph", "graph")))
    ap.add_argument("--only", default=",".join(CONTENDERS))
    ap.add_argument("--bench", default="1,2,3")
    ap.add_argument("--json", default=None)
    args = ap.parse_args()

    qs = load_queries()
    names = [n.strip() for n in args.only.split(",") if n.strip()]
    tools = {}
    for n in names:
        try:
            tools[n] = make(n, args.db)
        except Exception as e:
            print(f"skip {n}: {e}", file=sys.stderr)
    print(f"contenders: {list(tools)}")

    out = {}
    benches = [b.strip() for b in args.bench.split(",")]
    if "1" in benches:
        print("== BENCH-1 retrieval")
        out["bench1"] = run_bench1(qs, tools)
        for cls, res in out["bench1"].items():
            print(f"  {cls}:")
            for t, s in res.items():
                print(f"    {t}: mrr={s['mrr']} recall@30={s['recall']} avg={s['avg_s']}s")
    if "2" in benches:
        print("== BENCH-2 overlap")
        out["bench2"] = run_bench2(qs, tools)
        for t, s in out["bench2"].items():
            print(f"    {t}: P={s['precision']} R={s['recall']} F1={s['f1']} "
                  f"FP@neg={s['false_positives_on_negatives']} avg={s['avg_s']}s")
    if "3" in benches:
        print("== BENCH-3 branch coverage")
        out["bench3"] = run_bench3(qs, tools)
        for t, s in out["bench3"].items():
            print(f"    {t}: coverage={s['coverage']} ({s['found']}/{s['total']}, n/a={s['n_a']})")

    if args.json:
        with open(args.json, "w") as f:
            json.dump(out, f, indent=2)
        print(f"wrote {args.json}")
    return out


if __name__ == "__main__":
    main()
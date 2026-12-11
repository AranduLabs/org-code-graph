# org-code-graph benchmark results — G vs simple baselines

*Runner: `bench/runner.py` · gold labels: `bench/queries.yaml` · corpus: the two fictional
orgs (org-fixture, seed 42), G measured on the published
[corpus-v3](https://github.com/AranduLabs/org-code-graph/releases/tag/corpus-v3) store (31 repos,
109 branches, 12,533 blobs, 102,716 symbols, index version 6).*

> **Re-measured on corpus-v3 (2026-12-11).** The G numbers below were first measured on a local
> sync that no release captured; they are now measured on the corpus-v3 release asset, so anyone can
> reproduce them (see [`REPRODUCE.md`](REPRODUCE.md)). Baselines (B0–B5) and the adversaries (C, F)
> scan the repositories' working trees, not our store, so their numbers are unchanged. What moved for
> G: by_name 0.256 → 0.219 MRR; by_behavior 0.359 → 0.447; cross_language 0.203 → 0.257; cross_repo
> 0.063 → 0.113; BENCH-2 F1 0.312 → 0.40 (FP on negatives 15 → 18); BENCH-3 3/20 → 3/17 (three
> items whose branch or project is no longer in the public corpus are excluded, see BENCH-3).

Contenders: **G** = org-code-graph (vector search over all branches) · **B0** ripgrep ·
**B1** git+ctags index · **B4** rg+heuristic rerank · **B5** ctags+rg. (B2 provider API and
B3 LLM-direct not run here: B2 is rate-limited default-branch-only — structurally identical
to B0/B1 for these benches; B3 is covered by the agent-harness design, BENCH-5, not yet run.)

## BENCH-1 — "does this already exist?" (MRR / Recall@30, 60 gold-labeled queries)

| class | G | B0 rg | B1 ctags | B4 rg+rerank | B5 ctags+rg |
|---|---|---|---|---|---|
| by_name (15) | **0.219 / 0.20** | 0.000 | 0.171 / 0.13 | 0.100 / 0.20 | 0.000 |
| by_behavior (15) | **0.447 / 0.43** | 0.000 | 0.005 | 0.000 | 0.000 |
| cross_language (15) | **0.257 / 0.23** | 0.033 / 0.07 | 0.055 / 0.07 | 0.033 / 0.07 | 0.067 / 0.07 |
| cross_repo (15) | **0.113 / 0.10** | 0.017 / 0.03 | 0.002 | 0.017 / 0.03 | 0.000 |
| avg latency | 0.2 s | ~2 s | 0.15 s | ~1.5 s | ~1.5 s |

**Read:** G wins every class. Literal tools only score when the query happens to contain the
identifier (by_name) — and even there G's MRR is ~1.3× B1's. On behavioral and cross-language
queries the baselines are effectively blind (B0/B1 ~0). Note the absolute numbers are honest:
bge-small ranks some correct symbols below top-30 for vague phrasings (see product findings).

## BENCH-2 — "is a colleague already building this?" (P/R/F1 over (repo, branch) pairs)

Protocol: 10 gold in-flight features (planted twins/WIP), 10 negatives; G at its own defaults
(top_k=10, min_score=0.8, long-lived branches ignored).

| tool | P | R | F1 | FP on negatives | avg/call |
|---|---|---|---|---|---|
| **G** | 0.353 | **0.462** | **0.400** | 18 (≈1.8/query) | 1.3 s |
| B0/B1/B4/B5 | 0 | 0 | 0 | 0 | 0 |

**Read:** baselines are structurally incapable (branch-blind: they see one checked-out tree
and have no notion of in-flight work). G is the only contender — recall 0.462 over the
strict (repo, branch) pair protocol; the twins were found in earlier end-to-end checks.

## BENCH-3 — branch-only content coverage (25 planted branch-hidden symbols)

Ground truth: paths existing on a feature/intg/develop/`production` branch but *not* on the
default branch (8 items n/a: 5 branches that only modify existing files, plus 3 no longer in the
public corpus — `experiments-sandbox@feature/never-finished` was deleted on GitHub and the
`internal-tools` project is archived, which `sync` skips. No contender found any of the three in
the original run, which scored them as misses out of 20.)

| tool | coverage |
|---|---|
| **G** | **3/17 (18%)** |
| B0/B1/B4/B5 | 0/17 (0%) |

**Read:** literal tools are 0 by construction (branch-only files are absent from the
default-branch worktree they scan). G is the only tool that surfaces any branch-only work —
but its absolute coverage via natural-language queries is low: WIP/garbage files
(the planted `wip/*.py`) carry little semantic signal for bge-small and don't rank top-30.
Honest product finding: **branch-only *undocumented* work is weakly discoverable**; the
`overlap` tool (BENCH-2) is the better path to it than raw `search` (BENCH-3).

## Product findings (beyond the scoreboard)

1. **Overlap score floor:** bge-small-en-v1.5 cosine similarities cluster high; nonsense
   queries score 0.80–0.81 against branch-only symbols, right at the product's default
   `min_score=0.8` → ≈1.8 false (repo, branch) pairs per nonsense query. Twins score
   0.87–0.93. **A 0.85 threshold eliminates every FP** (18 → 0; P 0.353 → 0.833, F1 0.40 →
   0.53) **at the cost of one true pair** (recall 0.462 → 0.385) on corpus-v3. The default is
   still 0.8.
2. **Overlap latency** is hit-count dependent: 1.3 s avg (top-10) at defaults on corpus-v3
   (5.5 s on the original local store), more on hit-rich queries (top-50), from the
   `NOT EXISTS` per-symbol body-hash subqueries.
3. **Search vs overlap asymmetry:** `find_similar_implementations` (0.2 s) is fast and
   strong on names/behavior; branch-only WIP discovery via plain search is weak (BENCH-3)
   — steer agents to `check_branch_overlap` for "is someone building this".

## Harness notes

- Fairness: identical corpus on disk; identical top-k protocols (G at product defaults);
  file-level half-credit (0.5) for path-only tools so they aren't strawmen on BENCH-1.
- Bugs found in the harness while building it (all fixed): ctags `%n` vs `%N`, G's grouped
  `locations`, `check_branch_overlap(ignore_branches=…)` signature drift between installed
  and editable source, BENCH-3 ground truth not applicable to modified-file branches.
- Reproduce: see [`REPRODUCE.md`](REPRODUCE.md) — import the corpus-v3 store, `sync`, then
  `OcgBenchCORPUS=… python bench/runner.py --json out.json` from the directory holding the store
  (G needs the project venv: `~/.local/share/uv/tools/org-code-graph/bin/python`).
- Raw numbers: `bench/results_b1.json`, `bench/results_b2.json`, `bench/results_b3.json`.
---

## Adversaries added: codebase-memory-mcp (C) and graphify (F)

Real competing products, indexed on the same corpus (checked-out default branches —
both are branch-blind by architecture):

- **C** = [codebase-memory-mcp](https://github.com/DeusData/codebase-memory-mcp) v0.12.1 —
  pure-C MCP server, 17 tools, BM25 over camelCase-split symbols with structural boosting
  (Functions +10, Routes +8, Classes +5), per-repo `index_repository` projects.
- **F** = [graphify](https://github.com/Graphify-Labs/graphify) — tree-sitter AST knowledge
  graph (`graphify extract --code-only`), no vector store; deterministic node match over
  id/label/docstring text, camelCase query split, stopword filter.

### BENCH-1 (MRR / Recall@30, same 60 NL queries for everyone)

| class | G (ours) | C (CBM) | F (graphify) |
|---|---|---|---|
| by_name | 0.219 | 0.036 | **0.372** / **0.40** |
| by_behavior | **0.447** | 0.003 | 0.264 |
| cross_language | **0.257** | 0.000 | 0.112 |
| cross_repo | **0.113** | 0.000 | 0.015 |
| avg latency | 0.2 s | 0.4–2.2 s | 0.15 s |

**Honest reading:**

- **F (graphify) beats G on by-name queries** (0.372 vs 0.219) — deterministic AST node
  matching is *better than embeddings* when the query names the thing. Real finding, not
  a harness artifact: its file/symbol/doc nodes rank exact names first.
- **G wins everywhere else** — behavior, cross-language, cross-repo — where semantic
  matching has to bridge phrasing and language boundaries (F drops to 0.11/0.02).
- **C (CBM) underperforms both, but for structural reasons we verified by hand:**
  1. BM25 is noise-sensitive to NL filler: "where is the X class defined" boosts junk
     test names containing "where/used" over the gold symbol.
  2. In identifier-mode ("kafka publisher", "KafkaPublisher") CBM *does* rank gold first
     within a project — but its per-repo indexes merge badly: BM25 ranks aren't
     calibrated across projects, so a junk hit in a big repo (rank 39) beats gold in a
     small one (rank 11). No cross-project merged search exists (`cross-repo-intelligence`
     mode only matches Routes/Channels).
  - Identifier-mode supplementary run (on the original local store): C MRR 0.125 vs G 0.256
    on the same gold set.

### BENCH-2 / BENCH-3

C and F score **0 by construction** — both index the checked-out tree only; they have
no notion of other branches, so "is a colleague building this on a branch" is
unanswerable and branch-only content is invisible. G remains the only tool that answers
either (BENCH-2 F1 0.40; BENCH-3 coverage 18%).

### Verdict vs adversaries

The moat holds: **branch-awareness is unique** (BENCH-2/3), and semantic search beats
deterministic matching on *intent* queries (behavior/cross-language/cross-repo).
The one honest loss: **graphify's AST node match wins on by-name lookups** — if a user
knows the identifier, a deterministic graph is faster (0.15 s) and more precise than
embeddings. Worth stealing: graphify's exact-name-first ranking as a pre-filter over
G's vector results.

### Re-run confirmation (2026-12-08, original local store)

Re-ran BENCH-1/2/3 with C and F on the current tree (post agent-A/B merge,
`5a746b2`): every number reproduced **exactly** (BENCH-1 MRRs identical per
class; BENCH-2 G F1 0.312 with FP@neg 15; BENCH-3 G 15%, C/F 0) — the suite is
deterministic end-to-end (seed-42 corpus, fixed adapter scoring, product
defaults unchanged). Reference numbers are therefore stable across machines
given the published public orgs.

# Reproducing the benchmark

The benchmark suite (`bench/runner.py` + gold labels `bench/queries.yaml`) runs against
a corpus of **two published fictional organizations**. Everything is public — **no tokens
required**.

## Corpus

| Org | Where | Contents |
|---|---|---|
| Heliora Labss | https://github.com/Heliora-Labss | 15 repos (1 empty, 1 archived-skip case) |
| Vireo Health | https://gitlab.com/vireo-health1 | 16 projects across 4 subgroups (1 archived) |

Fabricated on purpose (deterministic, `org-fixture` seed 42): cross-repo references
(shared DBs/topics/buckets), twin features implemented independently in two repos,
`modified` branches, WIP/garbage branches, a `production` default branch, vendored
drifted config loaders, an oversized >512KB file, binary assets. See
`bench/RESULTS.md` for what each is for.

## Steps

1. **Install org-code-graph** (see root README): `./install.sh` or
   `uv tool install --python 3.12 .`

2. **Get the indexed corpus.** Fastest, and what the reference numbers were measured on: import the
   [corpus-v3](https://github.com/AranduLabs/org-code-graph/releases/tag/corpus-v3) store and `sync`
   (clones the git mirrors; nothing is re-parsed):

   ```bash
   mkdir corpus && cd corpus
   curl -LO https://github.com/AranduLabs/org-code-graph/releases/download/corpus-v3/org-code-graph-corpus.tgz
   org-code-graph import org-code-graph-corpus.tgz && org-code-graph sync   # ≈ 2 min
   ```

   Or sync it from scratch — both orgs are public, so no tokens:

   ```yaml
   # org-code-graph.yaml
   database: {path: .org-code-graph/graph}
   cache_dir: .org-code-graph
   sources:
     - {provider: github, org: Heliora-Labss}
     - {provider: gitlab, group: vireo-health1}
   ```

   ```bash
   org-code-graph sync          # ~30 min first run (103k symbols), then ~1 min
   ```

3. **Get a working tree of the corpus** (the baselines scan files; the runner also
   needs it for branch ground-truth). For G alone, the bare mirrors `sync` created are enough:
   link `heliora/<repo>` to `.org-code-graph/repos/github/Heliora-Labss/<repo>.git` and
   `vireo/<repo>` to `.org-code-graph/repos/gitlab/vireo-health1/<group>/<repo>.git`.
   The baselines need checkouts:

   ```bash
   git clone https://github.com/Heliora-Labss/<repo> heliora/<repo>      # x15
   git clone https://gitlab.com/vireo-health1/<group>/<repo> vireo/<repo>  # x16
   ```

   (Or regenerate the whole thing with the `org-fixture` toolkit — seed 42.)

4. **Run the benchmark** from the directory holding the store (the runner's `--db` defaults to
   `./.org-code-graph/graph`):

   ```bash
   export OcgBenchCORPUS=/path/to/corpus       # test-corpus layout: heliora/ vireo/
   ~/.local/share/uv/tools/org-code-graph/bin/python /path/to/org-code-graph/bench/runner.py \
       --bench 1,2,3 --json results.json
   ```

   `--only G,B0,B1,B4,B5` selects contenders (B = baselines; B2 = provider API search is
   rate-limited, B3 = LLM-direct is covered by the agent-harness design, not automated).

## Expect

- **BENCH-1** (retrieval, 60 gold queries): G first on every class; literal baselines
  near zero except on by-name queries.
- **BENCH-2** (overlap, 10 positives + 10 negatives): G is the *only* contender —
  branch-blind baselines cannot answer (0 by construction).
- **BENCH-3** (branch-only coverage, 25 items, 17 applicable on the public corpus): G is the only non-zero (3/17); expect low
  absolute coverage via natural-language search (planted WIP files carry little
  embedding signal) — see `RESULTS.md` product findings.

Raw reference numbers (G measured on corpus-v3): `bench/results_b{1,2,3}.json`. Exact reproduction of the numbers
additionally requires the same corpus *state* (branch set, including dependabot branches
GitHub added organically since) — but the planted ground truth in `queries.yaml` is
versioned with the corpus and stays valid.

## Caveats

- The `internal-tools` GitLab project is archived — `sync` skips it by default
  (`include_archived=false`). It is part of the fixture; unarchive a copy if you need it.
- `tmp-canary` was deleted during lifecycle testing (phase 5) and `status-page`,
  `empty-sandbox` were added later: repo counts are 31 as of `RESULTS.md`.
- G's adapter loads the embedding model from the db's cache dir; first call fetches it.
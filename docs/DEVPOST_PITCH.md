# Devpost submission — org-code-graph (Relate by Neo4j Hackathon)

**Tagline:** Before your AI agent writes another line, it should check whether a colleague already wrote it.

**Demo video:** [YouTube link — upload the 1:48 .webm as unlisted]

**Repo:** https://github.com/AranduLabs/org-code-graph

---

## Inspiration

AI coding agents are the biggest productivity leap in a decade. They're also the biggest **waste
accelerator** nobody's talking about. Every agent operates in a silo — one repo, one branch. It
can't see that Marta pushed the same feature yesterday, or that Lucas is working on it right now.
The result isn't just duplicate code — it's duplicate tokens, duplicate review time, duplicate
bugs. Your agent is burning your API budget writing code that already exists.

Marta pushes `DeviceHealthScoringPolicy` on `feature/fleet-alerts` of `control-api`. The next day
Lucas starts the same policy, same class name, in `device-simulator` — a repo Marta has never
cloned. Nobody notices until code review. Her AI agent doesn't notice either: it sees one repo,
one checked-out branch, and would happily write a third copy. `grep`, ctags, GitHub search,
Sourcegraph — every code intelligence tool is just as blind. They only index the default branch.

The reason nobody has solved this is architectural. Every code intelligence tool indexes only the
default branch. But the code that matters — the code being written *right now* — lives on
unmerged branches. To see it, you need to index every branch of every repo, deduplicate files by
content hash so you don't re-parse the same blob 40 times, and mix vector search with graph
traversal so you can ask "similar, but not on `main`." That's only practical with an embedded
graph database — no server, no API keys, one file.

## What it does

`org-code-graph overlap "score device health against a threshold"` answers in ~2 s:

```
0.913  DeviceHealthScoringPolicy.applies  · control-api   branch feature/fleet-alerts    new · Marta Iglesias
0.913  DeviceHealthScoringPolicy.applies  · device-simulator  branch feature/fleet-scenarios  new · Lucas Bergmann
```

Two people, two repos, two unmerged branches, the same feature. Found before anyone wastes a week.

The graph keeps paying after the catch. Five questions, one embedded Relate store:

1. **"Does this already exist somewhere?"** — semantic search over 102k symbols across 31 repos
   (GitHub + GitLab), mixing vector embeddings with graph traversal in one Cypher query.
2. **"Is a colleague already building this on another branch?"** — `overlap` / `check_branch_overlap`:
   finds semantically similar symbols, then the graph filters to only those *not on the default
   branch*. The only tool that can answer this question at all.
3. **"What does this diff break?"** — `review`: symbols instead of lines, callers outside the
   diff, code it duplicates, overlapping branches, HTTP consumers in other repos. Works on an
   indexed branch or on your working tree before you commit.
4. **"What could we consolidate?"** — `duplicates --cross-repo`: one config loader copied into
   30 repos across both GitHub and GitLab orgs, found as an exact-copy cluster.
5. **"Who calls this endpoint from the other repos?"** — `endpoints`: front-end hooks behind a
   backend route, matched across languages and frameworks.

For AI agents: a 12-tool MCP server (`discover_repos`, `find_similar_implementations`,
`check_branch_overlap`, `get_symbol_source`, `trace_calls`, `review_changes`,
`find_consolidation_candidates`, `trace_endpoint`, `trigger_sync`, `run_cypher`, `status`,
`get_repo_structure`). Agents read one symbol's source and call tree instead of whole files —
measured at **52% fewer tokens and ~2× faster** for real Claude Code runs.

## How we built it

**Relate is the reason this project exists.** Three capabilities make the all-branches architecture
practical, and each is only possible because Relate is embedded:

1. **Content-addressed file blobs.** `(:Branch)-[:CONTAINS_FILE {path}]->(:FileBlob {sha})` means
   a file unchanged across 40 branches is one node, parsed and embedded once. Re-syncs only touch
   blobs that are new to the graph. Without this, indexing every branch would be 40× the work —
   impractical without a server.
2. **Vector + graph in one Cypher query.** `overlap` finds semantically similar symbols via vector
   index, then the graph filters to only those *not on the default branch*. That's a single query
   mixing embeddings with graph patterns — only possible because Relate keeps vectors, full-text,
   and the graph in one embedded store.
3. **Zero infrastructure.** One local directory, no server, no API keys, no signup. Judges can
   clone, install, and run the full corpus on their laptop.

**Mode:** directory store (`relate-db` 1.5.0, embedded Python API). Why directory: the graph must
survive across syncs and be inspectable by judges. A single `.rl` file would work but the directory
format supports concurrent read-only connections (MCP server + CLI + viz all at once).

**Pipeline:** Universal Ctags parses symbols from bare git mirrors (GitHub + GitLab REST APIs).
Tree-sitter extracts call relationships. Fastembed (`BAAI/bge-small-en-v1.5`, local, no API)
generates embeddings. Everything lands in Relate via parameterized Cypher with atomic blob batches.
The MCP server wraps the same Python API, exposing 12 tools to Claude Code, pi, and any MCP client.

**Corpus:** [Heliora-Labss](https://github.com/Heliora-Labss) (GitHub, 17 repos) +
[vireo-health1](https://gitlab.com/vireo-health1) (GitLab, 14 repos) — 31 repos, 108 branches,
102,716 symbols, pre-indexed and released as a downloadable tarball so judges don't wait for a sync.

**Relate capabilities used:** property graph with uniqueness constraints and range indexes; vector
index + `SEARCH … IN (VECTOR INDEX …) SCORE AS score` combined with graph patterns, `EXISTS {}`
subqueries and aggregations in a single Cypher query; full-text index (`symbol_text`);
transactions (atomic blob batches and branch updates); directory store with concurrent read-only
connections; graph results rendered with `neo4j-viz`.

**Third-party tools:** Universal Ctags, tree-sitter via `tree-sitter-language-pack`, fastembed
with `BAAI/bge-small-en-v1.5`, MCP Python SDK, Typer + Rich (CLI), httpx (GitHub/GitLab REST),
PyYAML, git, uv. No LLM or paid service is called at runtime.

**AI tools used to build it:** the project was developed with Claude Code (Anthropic) as the main
coding assistant, plus Copilot Chat for review and planning. A human directed the architecture,
wrote the benchmark protocol, and verified every number.

## Challenges we ran into

- **Branch-blindness is structural, not accidental.** grep, ctags, GitHub code search, Sourcegraph,
  and every competitor we tested (codebase-memory-mcp, graphify) only index the checked-out tree
  or the default branch. There is no "just add a flag" fix — you need a graph that models branches
  as first-class nodes, content-addresses files so you don't re-index the same blob 40 times, and
  can filter vector search results by graph properties. Relate's embedded architecture made this
  possible; a client-server database would have made the per-branch overhead prohibitive.
- **Embedding quality varies by language.** Our BGE-small model works well for Python and
  TypeScript but struggles with Go and Rust — the same function in different languages can score
  below our similarity threshold. Per-language embedding models are the obvious fix, but we ran
  out of time.
- **The index is stale.** We built the corpus against parser version 1; Relate is now at version 5.
  A `sync --reindex` (~19 min) would add clone hashes, HTTP endpoint detection, and C# support,
  but we prioritized the benchmark protocol and agent integration over re-indexing.
- **Competitor benchmarking is hard to do fairly.** We published the full protocol, planted gold
  labels, and ran every tool with its own recommended setup. graphify beats us on by-name lookups
  (deterministic AST match vs our embeddings) — we report this honestly instead of hiding it.

## Accomplishments that we're proud of

- **Real agent benchmarks, not synthetic claims.** 10 gold-labelled tasks, real Claude Code runs
  (`claude -p`, Sonnet), with vs without the MCP server, 2 repetitions, isolated settings. Result:
  **52% fewer tokens, ~2× faster, same 20/20 correct answers.** We also ran a codebase-memory-mcp
  arm in the same harness — it used 10% *more* tokens. The full protocol and raw results are in
  [`bench/AGENT_AB.md`](https://github.com/AranduLabs/org-code-graph/blob/main/bench/AGENT_AB.md).
- **Honest competitor benchmarks.** We tested against codebase-memory-mcp (BM25) and graphify (AST
  graph) on the same corpus with planted gold labels. We win on intent queries and we're the
  **only** tool that can even attempt branch-overlap queries. We lose on by-name lookups to
  graphify's deterministic AST match — and we say so. Full results in
  [`bench/RESULTS.md`](https://github.com/AranduLabs/org-code-graph/blob/main/bench/RESULTS.md).
- **Multi-provider, multi-branch.** GitHub + GitLab, 31 repos, 108 branches, 102k symbols — all
  in one local directory. No other tool in this space spans providers or indexes branches at all.
- **The agent actually uses it.** We ran the real prompt through pi (coding agent) with the
  org-code-graph MCP server: it called `find_similar_implementations` →
  `check_branch_overlap` → `get_symbol_source`, found both Marta's and Lucas's branches, then
  wrote a policy that superseded both copies with 7 passing tests. The agent checked the org
  before writing code — exactly the workflow we designed for.
- **Two developers, one week of evenings.** Already at parity or better with two purpose-built
  competitors, with an architectural moat no checked-out-tree indexer can cross.

## What we learned

- **An embedded database changes the architecture completely.** Content-addressing files by SHA
  so 40 branches share one parse is only practical when the database runs in-process — a
  client-server DB would make the per-blob round-trips prohibitive. Relate's embedded design
  isn't just convenient; it's what makes the all-branches approach feasible at all.
- **Vector search finds what *looks* similar; only the graph can say what *is* similar.** Our
  `overlap` query combines both in one Cypher statement — embeddings find candidates, the graph
  filters to non-default branches. Neither alone would work.
- **Benchmarks matter more than claims.** Every hackathon entry says their tool is fast. We ran
  real Claude Code, measured real tokens, and published the raw JSON. The 52% number isn't
  estimated — it's the median of 20 real runs.
- **Honesty about losses builds trust.** graphify beats us on by-name lookups. We say so, explain
  why (deterministic AST match vs embeddings), and commit to fixing it. Judges have seen enough
  hackathon entries that only report wins — a project that reports its losses is more credible.
- **The branch-awareness moat is real.** Every competitor we tested is structurally incapable of
  answering "is a colleague building this on another branch?" — they don't model branches at all.
  That's not a feature gap; it's an architectural choice. Relate's graph model makes it possible;
  nothing else in the space does.

## What's next for org-code-graph

- **Per-language embedding models** to close the gap with graphify on by-name lookups and improve
  cross-language recall.
- **Incremental re-indexing** so a `sync` after one new commit touches only the changed blobs,
  not the whole repo.
- **A live web demo** with Relate WASM — the viz already renders as standalone HTML; making it
  queryable in the browser would let judges explore without installing anything.
- **More agent integrations** — we've tested with Claude Code and pi; Copilot Chat and Cline are
  next, with pre-built MCP configs for each.
- **Publish the benchmark as a leaderboard** so other tools can run the same protocol and compare
  honestly. The harness, corpus, and gold labels are all in the repo.

## Built With

- [python](https://devpost.com/software/built-with/python)
- [relate](https://relatedb.ai/)
- cypher
- mcp
- fastembed
- tree-sitter
- universal-ctags
- claude-code

## Try it out

- [github.com](https://github.com/AranduLabs/org-code-graph)

### Judges, reproduce in 5 minutes

```bash
git clone https://github.com/AranduLabs/org-code-graph.git && cd org-code-graph && ./install.sh
curl -LO https://github.com/AranduLabs/org-code-graph/releases/download/corpus-v1/org-code-graph-corpus.tgz
org-code-graph import org-code-graph-corpus.tgz
org-code-graph overlap "score device health against a threshold"
```

No API keys, no paid services, no LLM calls. Full details in the
[README](https://github.com/AranduLabs/org-code-graph), benchmarks in
[bench/](https://github.com/AranduLabs/org-code-graph/tree/main/bench).

---

## Submission checklist

- [x] Public repo tagged `relate` + `relate-hackathon` + `relate-neo4j-hackathon`
- [x] Persistent Relate store (local directory, judge-inspectable)
- [x] Working code: CLI + MCP server (12 tools) + tests
- [x] README with setup + judge quickstart (3 escalating paths)
- [x] Benchmarks: agent A/B, competitor comparisons, reproduction steps
- [x] Demo video (1:48, silent .webm — upload to YouTube/Vimeo unlisted)
- [ ] Corpus release on GitHub Releases
- [ ] Re-index with `sync --reindex` to remove parser v1→v5 warning

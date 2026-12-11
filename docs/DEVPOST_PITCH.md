# Devpost submission — org-code-graph (Relate by Neo4j Hackathon)

## One-liner

**Before your AI agent writes another line, it should check whether a colleague already wrote it.**
org-code-graph gives agents (and their humans) shared memory across every repo and every branch —
built on Relate, proven with real benchmarks.

---

## The moment it clicks

Marta pushes `DeviceHealthScoringPolicy` on `feature/fleet-alerts` of `control-api`. The next day
Lucas starts the same policy, same class name, in `device-simulator` — a repo Marta has never
cloned. Nobody notices until code review.

Her AI agent doesn't notice either. It sees one repo, one checked-out branch, and would happily
write a third copy. `grep`, ctags, GitHub search, Sourcegraph — every code intelligence tool is
just as blind. They only index the default branch.

`org-code-graph overlap "score device health against a threshold"` answers in ~2 s:

```
0.913  DeviceHealthScoringPolicy.applies  · control-api   branch feature/fleet-alerts    new · Marta Iglesias
0.913  DeviceHealthScoringPolicy.applies  · device-simulator  branch feature/fleet-scenarios  new · Lucas Bergmann
```

Two people, two repos, two unmerged branches, the same feature. Found before anyone wastes a week.

## Why nobody has solved this

AI coding agents are the biggest productivity leap in a decade. They're also the biggest **waste
accelerator** nobody's talking about. Every agent operates in a silo — one repo, one branch. It
can't see that Marta pushed the same feature yesterday, or that Lucas is working on it right now.
The result isn't just duplicate code — it's duplicate tokens, duplicate review time, duplicate
bugs. Your agent is burning your API budget writing code that already exists.

The reason nobody has solved this is architectural. Every code intelligence tool indexes only the
default branch. But the code that matters — the code being written *right now* — lives on
unmerged branches. To see it, you need to index every branch of every repo, deduplicate files by
content hash so you don't re-parse the same blob 40 times, and mix vector search with graph
traversal so you can ask "similar, but not on `main`."

## How Relate makes it possible

Three things have to be true for that answer to exist, and each is only practical because Relate
is an **embedded** database:

1. **Index all active branches of every repo** — 108 branches across 31 repos (GitHub + GitLab)
   in the demo corpus. No server, no per-branch cost, one local directory. Relate's embedded
   architecture makes this zero-infrastructure.

2. **Content-address every file.** `(:Branch)-[:CONTAINS_FILE {path}]->(:FileBlob {sha})` means
   a file unchanged across 40 branches is one node, parsed and embedded once. Re-syncs only touch
   blobs that are new to the graph. Without this, indexing every branch would be 40× the work.

3. **Mix vector search with graph traversal in one Cypher query.** `overlap` finds semantically
   similar symbols, then the graph filters to only those *not on the default branch*. That's a
   single query mixing embeddings with graph patterns — only possible because Relate keeps
   vectors, full-text, and the graph in one embedded store.

## What else the graph answers

The graph keeps paying after the catch:

- **"What does this diff break?"** — `review`: symbols not lines, callers outside the diff,
  endpoint consumers in other repos.
- **"What could we consolidate?"** — `duplicates --cross-repo`: one config loader copied into
  30 repos across both GitHub and GitLab orgs.
- **"Who calls this endpoint from the other repos?"** — `endpoints`: front-end hooks behind a
  backend route, matched across languages and frameworks.
- **"Show me the source of one symbol, not the whole file."** — `get_symbol_source` + `trace_calls`
  let agents read exactly what they need, measured at **52% fewer tokens**.

## The receipt

Real Claude Code runs, same 10 tasks, with vs without the org-code-graph MCP server:

| | without org-code-graph | with org-code-graph |
|---|---|---|
| **tokens (median)** | 217,575 | 86,969 |
| **time per task (median)** | 37.85 s | 20.35 s |
| **correct answers** | 20/20 | 20/20 |
| **finding in-flight work on other branches** | impossible | ✓ |

**52% fewer tokens, ~2× faster, same accuracy.** Same answers, half the cost.

We also benchmarked against two real competitors — [codebase-memory-mcp](https://github.com/DeusData/codebase-memory-mcp)
(BM25) and [graphify](https://github.com/Graphify-Labs/graphify) (AST graph) — same corpus, planted gold labels,
published protocol. We win on intent queries (behavioral, cross-language, cross-repo) and we're the **only** tool
that can even attempt "is a colleague building this on another branch?" — the others are structurally branch-blind.
One honest loss: on by-name lookups graphify's deterministic AST match beats our embeddings. It's next on our
steal list.

## The underdog close

This is two developers, evenings and weekends, one week — already at parity or better with two purpose-built
competitors, with an architectural moat no checked-out-tree indexer can cross. Given a couple of months to really
learn Relate — query plans, per-language embeddings, the exact-name pre-filter — we intend to take that last row
too, and publish the benchmarks that prove it.

**org-code-graph: shared memory for AI agents, built on Relate.**

---

## Judges, reproduce in 5 minutes

```bash
git clone https://github.com/AranduLabs/org-code-graph.git && cd org-code-graph && ./install.sh
curl -LO https://github.com/AranduLabs/org-code-graph/releases/download/corpus-v1/org-code-graph-corpus.tgz
org-code-graph import org-code-graph-corpus.tgz
org-code-graph overlap "score device health against a threshold"
```

No API keys, no paid services, no LLM calls. Full details in the
[README](https://github.com/AranduLabs/org-code-graph), benchmarks in
[bench/](https://github.com/AranduLabs/org-code-graph/tree/main/bench).

## Submission checklist

- [x] Public repo tagged `relate` + `relate-hackathon` + `relate-neo4j-hackathon`
- [x] Persistent Relate store (local directory, judge-inspectable)
- [x] Working code: CLI + MCP server (12 tools) + tests
- [x] README with setup + judge quickstart (3 escalating paths)
- [x] Benchmarks: agent A/B, competitor comparisons, reproduction steps
- [x] Demo video (1:48, silent .webm — upload to YouTube/Vimeo unlisted)
- [ ] Corpus release on GitHub Releases
- [ ] Re-index with `sync --reindex` to remove parser v1→v5 warning

# Devpost submission — org-code-graph (Relate by Neo4j Hackathon)

## One-liner

**Before your AI agent writes another line, it should check whether a colleague already wrote it.**
org-code-graph gives agents (and their humans) shared memory across every repo and every branch —
built on Relate, proven with real benchmarks.

---

## Inspiration

We build across several repositories with AI coding agents next to us, and kept running into the
same problem. The code that matters is rarely on main of the repo you have open. It's on someone's
unmerged branch, or in a service you never cloned. Two engineers end up building the same feature
in two services, nobody notices until review, and the agent happily writes a third copy after
spending tens of thousands of tokens reading whole files. Code search tools only look at default
branches; agent tools only look at one repo. We wanted something that looks at the whole
organization, all of its branches, the way a team actually works.

## What it does

org-code-graph indexes every repository and every active branch of a GitHub org or GitLab group
into one local Relate graph. Developers use it from a CLI and coding agents use it over MCP. It
answers the questions you should ask before writing code:

- **Does this already exist?** Semantic search over functions, classes and methods across all
  repos, in any language.
- **Is someone already building it?** `overlap` finds similar work on unmerged branches, with
  author and date.
- **What does this diff really change?** `review` works on symbols instead of lines. It flags
  callers outside the diff that break, code the diff duplicates, colleagues' branches doing the
  same thing, and front-end consumers of a changed endpoint. It also runs as a pre-commit hook.
- **What can we consolidate?** `duplicates` finds copies and renamed clones across repos and
  suggests a shared package.
- **Who calls this endpoint?** `endpoints` matches backend routes to client calls in other repos.

On our public 31-repo corpus, real Claude Code runs with org-code-graph gave the same correct
answers (20/20) with 52% fewer tokens and in about half the time compared with grep/git over full
clones.

## How we built it

- Python CLI (Typer) and MCP server, with Relate embedded in-process as the only datastore.
- Bare git mirrors, no checkouts: we read every branch with `for-each-ref`, `ls-tree` and
  `cat-file --batch`. Files are content-addressed (`Branch` → `FileBlob {sha}` → `Symbol`), so a
  file unchanged across 40 branches is parsed and embedded once, and re-syncs only touch new
  blobs.
- Universal Ctags extracts symbols; tree-sitter extracts calls and recovers methods ctags misses.
- fastembed (`bge-small-en-v1.5`) runs embeddings locally: no API keys, no paid services. Each
  symbol is embedded from its name, signature, docstring, called names and an excerpt of its body.
- Relate holds the graph, a vector index and full-text and range indexes. The key query mixes both
  worlds: `SEARCH … IN (VECTOR INDEX …)` for semantic similarity, plus a graph `NOT EXISTS {}`
  pattern that keeps only symbols absent from the default branch. That's what "in-flight work"
  means.
- `EXPOSES` / `CONSUMES` edges to `Endpoint` nodes connect HTTP routes across repositories.
- `export` / `import` shares a ready-made graph, so a teammate (or a judge) skips the first sync.
- Benchmarks run on two fictional public orgs we published with planted ground truth. They include
  gold-labelled retrieval, branch overlap, a token benchmark, and real `claude -p` A/B runs
  against no tool and against codebase-memory-mcp.

## Challenges we ran into

- **Calls across shared symbols.** A symbol lives in a blob shared across branches and repos, so a
  stored `CALLS` edge would be wrong on some branches. We store called names and resolve them per
  branch at query time.
- **Parsers miss things.** Universal Ctags skipped about 15% of the methods of a real ASP.NET API
  (multi-line attributes and nullable defaults), and it indexed import aliases as symbols. We
  added a tree-sitter recovery pass and an index version that tells users when to reindex.
- **Embedding scores cluster high.** With bge-small, nonsense queries score 0.80–0.81 against
  branch-only code, right at our default threshold, which produced false-positive overlaps.
  Long-lived branches (`stable`, `release/*`, `dependabot/*`) also looked like "work in progress"
  until we excluded them.
- **First sync is slow.** About 50 minutes for 31 repos and 100k symbols. Export/import brings a
  teammate to a working graph in about 10 seconds.
- **Being honest with benchmarks.** Our first harness had bugs, and our first token number came
  from a modeled baseline. We replaced the headline with real agent runs (52%) and kept the
  limitations in the repo.

## Accomplishments that we're proud of

- A question no comparable tool answers: "is a colleague already building this on another branch?"
  Grep, ctags, codebase-memory-mcp and graphify all score 0 there by construction.
- Measured, not claimed: in real Claude Code runs, half the tokens and about 2× faster with the
  same accuracy, while codebase-memory-mcp in the same setup used 10% more tokens than no tool.
- Judges can try it in minutes: one install command, a toy demo in 30 seconds, and the real
  31-repo corpus pre-indexed as a release.
- Built in about a week (first commit Dec 3), with 102 automated tests, GitHub and GitLab support,
  and a reproducible public benchmark corpus.

## What we learned

- **Relationships carry the use case, not only similarity.** "Similar code" is easy; "similar code
  that exists on a feature branch but not on main, by someone else, in another repo" is a graph
  question. Having vectors and graph patterns in one Relate query made it a single query instead
  of a pipeline.
- **Embeddings are not always the answer.** graphify's exact AST name matching beats our vectors
  when the user already knows the identifier. An exact-name-first stage belongs in front of
  semantic search.
- **Tokens are not cost.** Most of an agent's tokens are cache reads, so 52% fewer tokens became
  27% lower cost. Report both.
- **Modeled savings overstate.** Measure with the real agent.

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

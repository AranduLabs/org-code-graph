# org-code-graph

**Before your AI agent writes another line, it should check whether a colleague already wrote it.**
Shared memory for AI coding agents (and their humans) across every repo and every branch — built on
[Relate](https://relatedb.ai/), proven with real benchmarks.

---

AI coding agents are the biggest productivity leap in a decade. They're also the biggest **waste
accelerator** nobody's talking about. Every agent operates in a silo — one repo, one branch. It
can't see that Marta pushed the same feature yesterday, or that Lucas is working on it right now.
The result isn't just duplicate code — it's duplicate tokens, duplicate review time, duplicate
bugs. Your agent is burning your API budget writing code that already exists.

Marta pushes `DeviceHealthScoringPolicy` on `feature/fleet-alerts` of `control-api`. The next day Lucas starts the
same policy, same class name, in `device-simulator` — a repo Marta has never cloned. Nobody notices until code
review. Her AI agent doesn't notice either: it sees one repo, one checked-out branch, and would happily write a
third copy. `grep`, ctags, GitHub search, Sourcegraph — every code intelligence tool is just as blind. They only
index the default branch.

`org-code-graph overlap "score device health against a threshold"` answers in ~2 s:

```text
0.913  DeviceHealthScoringPolicy.applies  · control-api   branch feature/fleet-alerts    new · Marta Iglesias
0.913  DeviceHealthScoringPolicy.applies  · device-simulator  branch feature/fleet-scenarios  new · Lucas Bergmann
```

Two people, two repos, two unmerged branches, the same feature. Found before anyone wastes a week.

### Why nobody has solved this — and how Relate makes it possible

The reason is architectural. Every code intelligence tool indexes only the default branch. But the
code that matters — the code being written *right now* — lives on unmerged branches. To see it,
you need three things, and each is only practical because Relate is an **embedded** database:

1. **Index all active branches of every repo** — 109 branches across 31 repos (GitHub + GitLab)
   in the demo corpus. No server, no per-branch cost, one local directory. Relate's embedded
   architecture makes this zero-infrastructure.

2. **Content-address every file.** `(:Branch)-[:CONTAINS_FILE {path}]->(:FileBlob {sha})` means
   a file unchanged across 40 branches is one node, parsed and embedded once. Re-syncs only touch
   blobs that are new to the graph. Without this, indexing every branch would be 40× the work.

3. **Mix vector search with graph traversal in one Cypher query.** `overlap` finds semantically
   similar symbols, then the graph filters to only those *not on the default branch*. That's a
   single query mixing embeddings with graph patterns — only possible because Relate keeps
   vectors, full-text, and the graph in one embedded store.

And the graph keeps paying after the catch: review diffs as **symbols instead of lines** (`review`), spot
consolidation candidates across repos (`duplicates --cross-repo`: one config loader copied into 30 repos), trace
which front-end hooks in *other* repos call a backend route (`endpoints`), and let agents read one symbol's source
and call tree instead of whole files (`get_symbol_source`, `trace_calls`) — measured at **52% fewer tokens and ~2×
faster** for real Claude Code runs.

The five questions it answers:

1. **"Does this already exist somewhere?"** → `find_similar_implementations` / `org-code-graph search`
2. **"Is a colleague already building this on another branch?"** → `check_branch_overlap` / `org-code-graph overlap`
3. **"What does this 3,000-line diff really change, and what does it break?"** → `review_changes` /
   `org-code-graph review`: symbols instead of lines, callers outside the diff, code it duplicates, overlapping
   branches, HTTP consumers in other repos. Works on an indexed branch or on your working tree before you commit.
4. **"What could we consolidate?"** → `find_consolidation_candidates` / `org-code-graph duplicates`: copies, renamed
   clones and look-alike functions across repositories, with a suggestion (shared package or internal helper).
5. **"Who calls this endpoint from the other repos?"** → `trace_endpoint` / `org-code-graph endpoints`: the
   front-end hooks behind a backend route, and client calls nobody serves.

and helps agents understand code without reading whole files: one symbol's source (`get_symbol_source`) and its call
tree, what it uses and who uses it (`trace_calls`). Measure the savings on your own org with
[`scripts/benchmark_tokens.py`](#measuring-the-savings).

**Who it's for:** Marta and Lucas — engineers in organizations with many repositories and long-lived feature branches —
and the AI coding agents working next to them. Today both only see the one repository they have open, at the branch
that is checked out. org-code-graph gives them shared memory: one graph, every branch, every repo.

**The underdog close:** Two developers, evenings and weekends, one week — already at parity or better with two
purpose-built competitors, with an architectural moat no checked-out-tree indexer can cross. Given a couple of
months to really learn Relate — query plans, per-language embeddings, the exact-name pre-filter — we intend to
take the last row too, and publish the benchmarks that prove it.

## At a glance

On the public benchmark corpus ([Heliora-Labss](https://github.com/Heliora-Labss) on GitHub +
[vireo-health1](https://gitlab.com/vireo-health1) on GitLab: 31 repositories, 109 branches, 102,716 symbols):

```text
$ org-code-graph overlap "score device health against a threshold"
⚠ possible overlap with work on 10 symbol(s):
0.913  DeviceHealthScoringPolicy.applies(self, record: dict) -> bool  method · Python · Heliora-Labss/control-api
        branch feature/fleet-alerts:features/device_health_scoring.py:21 new · Marta Iglesias · 2026-12-04
0.913  DeviceHealthScoringPolicy.applies(self, record: dict) -> bool  method · Python · Heliora-Labss/device-simulator
        branch feature/fleet-scenarios:features/device_health_scoring.py:21 new · Lucas Bergmann · 2026-12-05
```

Two people, two repositories, two unmerged branches, the same feature: invisible to `grep`, ctags and provider code
search, which only see the default branch. Answered in ~2 s.

| | org-code-graph | baselines / other tools |
|---|---|---|
| Lookup tasks: right function ranked #1 / in top 5 (50 tasks) | 66% / 92% | — |
| Same tasks, tokens returned by the tools vs reading the files involved (modeled) | median 1.4k vs 13.3k per task (**84–92% fewer**) | — |
| Real Claude Code runs, same prompt, with vs without the MCP server (10 tasks × 2) | **52% fewer tokens, 27% lower cost, ~2× faster** (median 20 s vs 38 s, 9 vs 16.5 turns); 20/20 correct in both arms | codebase-memory-mcp in the same setup: 10% *more* tokens, 15% higher cost |
| "Does this already exist?" by behavior, no names in the query (15 queries, MRR) | 0.45 | ≈ 0 |
| In-flight work on other branches (10 planted twin features) | recall 0.46 | 0, by construction |
| `review` of a feature branch | flags an identical copy on a colleague's branch in another repo | — |
| `duplicates --cross-repo` | 15 clusters; `load_settings()` copied into 30 repos on GitHub *and* GitLab → "extract a shared package" | — |

Sources and caveats: [`bench/AGENT_AB.md`](bench/AGENT_AB.md) (agent runs, measured on an earlier local store; the other rows on the corpus-v3 release), [`bench/TOKENS_corpus.md`](bench/TOKENS_corpus.md) (token benchmark) and
[`bench/RESULTS.md`](bench/RESULTS.md) (gold-labelled retrieval vs baselines; read it for the limitations).

## We tested ourselves against two real competitors — here's where we honestly lose

We benchmarked org-code-graph on the same corpus against **ripgrep**, **git+ctags**, both combined, and two
shipping competitors: [codebase-memory-mcp](https://github.com/DeusData/codebase-memory-mcp) (BM25 search) and
[graphify](https://github.com/Graphify-Labs/graphify) (AST knowledge graph). Full protocol and raw numbers:
[`bench/RESULTS.md`](bench/RESULTS.md) — planted gold labels, identical top-k rules, everything reproducible
(`OcgBenchCORPUS=… python bench/runner.py`).

| query type | us | them |
|---|---|---|
| behavioral / cross-language / cross-repo intent ("does this already exist, by what it does") | **wins** | blind (rg, ctags, CBM ≈ 0) |
| "is a colleague building this on another branch?" | **only contender** (F1 0.40; every baseline 0 by construction — they never index branches) |
| **by-name lookup** ("the `kafka_publisher` function") | **loses** | graphify's deterministic AST match (MRR 0.372 vs our 0.219; faster, more precise) |

**What we do with that loss:** we say when to use the other tool — if you know the identifier, a deterministic
graph is better than embeddings, and graphify's exact-name-first ranking is next on our steal list as a pre-filter
over our vector results. We also found a failure mode in our own defaults along the way: an overlap
score floor of 0.8 admits ~1.8 false pairs per nonsense query; 0.85 eliminates them all, at the cost of one
true pair (recall 0.46 → 0.38).

**Where we're starting from:** this is two developers, evenings and weekends, one week. At parity-or-better with
two purpose-built competitors already, and the branch-awareness moat is architectural — nobody who indexes a
checked-out tree can cross it. Given a couple of months to really learn Relate — richer query plans, better
embedding models per language, the exact-name pre-filter, incremental re-embedding — we intend to beat every
contender in that table on every row, and we'll publish the benchmarks that prove it.

## Try it (judges: start here)

No API keys, no paid services, no LLM calls: embeddings run locally. A `GITHUB_TOKEN` is only needed for private
repos or to lift GitHub's anonymous rate limit (60 requests/hour).

> **Where the persistent Relate store is:** the main one is the release asset
> [`corpus-v3/org-code-graph-corpus.tgz`](https://github.com/AranduLabs/org-code-graph/releases/tag/corpus-v3),
> a Relate directory store for the real corpus (31 repos, 109 branches, ~103k symbols; 536 MB, too large for git).
> Option B below installs it. A ~150 KB toy store is also committed at
> [`examples/demo-graph/graph/`](examples/demo-graph/) so you can open a store straight from the clone, but
> it's only for inspection: the use case is in the corpus.

```bash
git clone https://github.com/AranduLabs/org-code-graph.git && cd org-code-graph
./install.sh                     # git + Universal Ctags + uv + the CLI; ends with `org-code-graph doctor`
```

**A. 30 seconds: toy org, fully offline after install.**

```bash
python3 scripts/make_demo.py demo && cd demo
org-code-graph sync                                   # ~10 s, downloads the embedding model once
org-code-graph overlap "retry a payment that failed"  # Alice's unmerged retry_failed_charge
org-code-graph viz wip                                # browser: all work in progress across the org
```

**B. ~5 minutes: the real corpus, pre-indexed** (31 repos on GitHub + GitLab, 536 MB download; import ≈ 20 s, `sync` ≈ 2 min). The archive is built with the current index (version 6: CALLS, SIMILAR_TO and endpoint-alias edges materialized in the store), so it matches the benchmarks in [`bench/`](bench/) exactly.

```bash
mkdir corpus && cd corpus
curl -LO https://github.com/AranduLabs/org-code-graph/releases/download/corpus-v3/org-code-graph-corpus.tgz
org-code-graph import org-code-graph-corpus.tgz       # installs the graph + writes org-code-graph.yaml
org-code-graph overlap "score device health against a threshold"
org-code-graph search "publish telemetry frames to kafka with batching"
org-code-graph duplicates --cross-repo
org-code-graph viz org
org-code-graph sync                                   # clones the mirrors (0 files re-parsed); then:
org-code-graph review --repo Heliora-Labss/control-api --branch feature/fleet-alerts
```

**C. From scratch** (~50 min on a laptop): the same corpus without the archive, with this `org-code-graph.yaml`:

```yaml
database: {path: .org-code-graph/graph}
cache_dir: .org-code-graph
sources:
  - {provider: github, org: Heliora-Labss}
  - {provider: gitlab, group: vireo-health1}
```

**With a coding agent:** `claude mcp add org-code-graph -- org-code-graph serve -c $PWD/org-code-graph.yaml`, then
ask Claude Code, from a clone of `control-api`: *"Add a policy that decides whether device health scoring applies to
a telemetry record."* It calls `check_branch_overlap` and `find_similar_implementations` before writing code
and points you to the two branches above. Setup for Cursor and OpenCode is [below](#mcp-server-for-coding-agents).

## Why a graph: what Relate does here

Relate is the only datastore: embedded in-process (`relate.connect`, no server), holding the graph, a 384-dim
vector index and range indexes in one local directory. The use case depends on **relationships**, not only on
similarity:

* **Branches share content through the graph.** `(:Branch)-[:CONTAINS_FILE {path}]->(:FileBlob {sha})` makes every
  file content-addressed: a file unchanged across 40 branches is one node, parsed and embedded once. Re-syncs only
  touch blobs that are new to the graph.
* **"In-flight work" is one query mixing vector search and graph patterns.** Overlap = semantically similar symbols
  that are reachable from a non-default branch *and* have no identical body reachable from the default branch:

  ```cypher
  MATCH (s:Symbol) SEARCH s IN (VECTOR INDEX symbol_embedding FOR $v LIMIT $k) SCORE AS score
  MATCH (r:Repository)-[:HAS_BRANCH]->(b:Branch)-[:CONTAINS_FILE]->(f:FileBlob)-[:DEFINES]->(s)
  WHERE score >= $min_score AND NOT b.is_default
    AND NOT EXISTS { MATCH (r)-[:HAS_BRANCH]->(d:Branch)-[:CONTAINS_FILE]->(:FileBlob)-[:DEFINES]->(s2:Symbol)
                     WHERE d.is_default AND s2.body_hash = s.body_hash }
  ```

  (simplified from [`db/queries.py`](src/org_code_graph/db/queries.py)).
* **Cross-repo contracts are edges.** `(:Symbol)-[:EXPOSES|CONSUMES]->(:Endpoint)` links a backend route to the
  front-end hooks in other repositories that call it, so a review can say who breaks.
* **Explorable.** `org-code-graph viz` renders any view (or your own Cypher) as an interactive graph, and agents
  get read-only Cypher through the `run_cypher` MCP tool (write clauses rejected, transaction always rolled back).

Call relationships are stored one level up: symbols are shared by blob across branches and repos, so a
symbol-to-symbol `CALLS` edge would be wrong on some branches. Instead sync writes
`(:Symbol)-[:CALLS]->(:CallName {name})` — what the source says, branch-independent — and each hop of
`trace_calls` resolves names against one branch's definitions as a single Cypher join. Similarity is the
same idea: sync materializes `(:Symbol)-[:SIMILAR_TO {score}]->(:Symbol)` edges (one vector-index search per
new symbol, run by Relate), so `duplicates` and `review` read their matches from the graph instead of
downloading embeddings into numpy.

## How it works

```
GitHub / GitLab API ──► repos, languages, topics
        │
git clone --bare (refs/heads only) ──► for-each-ref / ls-tree / cat-file --batch   (no checkouts)
        │
only NEW blob SHAs ──► ctags (batched) + tree-sitter calls ──► docstrings/comments ──► fastembed ──► Relate
```

* **Content-deduplicated:** branches point to `FileBlob {sha}` nodes; a file unchanged across 40 branches is parsed and
  embedded once. Re-syncs skip branches whose head commit did not move, prune deleted branches and orphaned blobs.
* **Overlap = new or modified work:** a symbol counts as overlap when it is reachable from a non-default branch and no
  symbol with the same body hash exists on the repo's default branch. Each hit is tagged `new` or `modified`, with the
  branch, its author and the date of its last commit.
  Long-lived branches that are not work in progress (`stable`, `*-maintenance`, `release/*`, `gh-pages`,
  `dependabot/*`, …) are skipped; tune the list with `overlap.ignore_branches` in `org-code-graph.yaml`
  (`[]` = consider every branch), or per call with `overlap --ignore-branch 'legacy/*'` / `--all-branches`.
* **Body-aware embeddings:** each symbol is embedded from its name, signature, docstring, the names it calls and an
  excerpt of its body, so undocumented or badly named code is still found by what it does.
* **Clone fingerprints:** `body_hash` (whitespace-insensitive body) finds exact copies; `shape_hash` (token
  structure with identifiers, strings and numbers abstracted) finds copy-paste-rename clones.
* **HTTP contracts:** routes exposed by FastAPI/Flask, Express/Koa/Fastify/Nest, Spring, ASP.NET (attributes and
  minimal APIs), gin/echo/chi/net/http, and client calls (`fetch`, axios, `@hey-api/openapi-ts` / openapi-fetch
  generated clients, `HttpClient`, `requests`/`httpx`, Angular `this.http`) become
  `(:Symbol)-[:EXPOSES|CONSUMES]->(:Endpoint {key: "GET /api/courses/{}"})`. Paths are normalized (host, query string
  and base-URL placeholder dropped, parameters → `{}`) and matched at query time, also by segment suffix, so
  `` fetch(`${API}/courses/${id}`) `` reaches `[Route("api/[controller]")] … [HttpGet("{id}")]`. Regex heuristics:
  dynamically built URLs are missed.
* **Calls resolved at query time:** each `Symbol` stores the plain names it calls (`calls`, from tree-sitter: `f()`,
  `obj.m()` → `m`, `pkg.Func()` → `Func`, `new Foo()` → `Foo`; attributed to the innermost enclosing symbol) and
  sync writes `(:Symbol)-[:CALLS]->(:CallName {name})` edges over them. Symbols are shared by blob across branches
  and repos, so symbol-to-symbol CALLS edges do not exist; each `trace_calls` hop resolves names against the
  definitions of one branch as one Cypher query (same file first; `ambiguous` when a name is defined several times;
  `external` when it is not defined on the branch). Name-based, so dynamic dispatch and same-named methods of
  unrelated classes are approximations. Languages: Python, JavaScript, TypeScript/TSX, Go, Java (well covered);
  Rust, Ruby, PHP, Kotlin, C, C++, C# (best effort). Grammars come from `tree-sitter-language-pack`
  (downloaded once; `install.sh` pre-fetches them); without a grammar a file just has no call data.

### Graph schema

```
(:Organization)-[:OWNS]->(:Repository)-[:HAS_BRANCH]->(:Branch)-[:CONTAINS_FILE {path}]->(:FileBlob)-[:DEFINES]->(:Symbol)
(:Symbol)-[:CHILD_OF]->(:Symbol)                       (method -> class)
(:Symbol {calls: [names]})                             (resolved to definitions by trace_calls)
(:Symbol)-[:EXPOSES|CONSUMES]->(:Endpoint {key, method, path})   (HTTP contracts, matched across repos)
(:Repository)-[:USES_LANGUAGE {percentage, bytes}]->(:ProgrammingLanguage)<-[:WRITTEN_IN]-(:FileBlob)
(:Repository)-[:HAS_TOPIC {source: provider|inferred}]->(:Topic)
```

Unique constraints on every node id. Vector index `symbol_embedding` (384 dims, cosine), full-text index
`symbol_text` (name, description) and range indexes `symbol_name`, `symbol_shape`, `symbol_body`. Queries use Relate's `SEARCH … IN (VECTOR INDEX … FOR $v LIMIT $k) SCORE AS score`.

## Install (macOS / Linux)

```bash
git clone git@github.com:AranduLabs/org-code-graph.git && cd org-code-graph
./install.sh                 # add --with-model to pre-download the embedding model (~130 MB)
```

`install.sh` installs everything the CLI needs and finishes with `org-code-graph doctor`:

1. **git + Universal Ctags** via `brew` (macOS) or `apt` / `dnf` / `yum` / `pacman` / `apk` / `zypper` (Linux).
2. **[uv](https://docs.astral.sh/uv/)** if missing.
3. **The CLI** as an isolated uv tool in `~/.local/bin/org-code-graph`, with a uv-managed Python 3.12 (your system
   Python is not touched; override with `ORG_CODE_GRAPH_PYTHON=3.13`).

Tested on macOS (Apple Silicon), Ubuntu 24.04 and Fedora 41. Options: `--source <pip spec>` (e.g.
`git+ssh://git@github.com/AranduLabs/org-code-graph.git` to install without cloning), `--no-system-deps`,
`--editable` (for development) and `--uninstall`. If `~/.local/bin` is not on your `PATH`, run `uv tool update-shell`.

Manual alternative: install git and Universal Ctags yourself, then `uv tool install --python 3.12 .` (or
`pip install .` on Python 3.11–3.14). On macOS the BSD `ctags` that comes first on `PATH` is skipped automatically.

## Quickstart

```bash
org-code-graph init                              # writes org-code-graph.yaml: edit `sources`
export GITHUB_TOKEN=...  GITLAB_TOKEN=...        # read access to the repos (private repos need it)
org-code-graph sync                              # first run downloads the embedding model once
org-code-graph overlap "what you are about to build"
org-code-graph viz org                           # opens the organization graph in the browser
```

Without `-c/--config`, every command reads `./org-code-graph.yaml`.

`org-code-graph.yaml` (see [`org-code-graph.example.yaml`](org-code-graph.example.yaml)):

```yaml
database: {path: .org-code-graph/graph}   # Relate directory store
cache_dir: .org-code-graph                # bare mirrors + embedding model
sync: {interval_minutes: 15}
sources:
  - {provider: github, org: my-org, token_env: GITHUB_TOKEN, exclude: ["*-archive"]}
  - {provider: gitlab, group: my-group/backend, base_url: https://gitlab.com}
  - {provider: github, repos: [octocat/Hello-World]}
  - {provider: local, org: acme, repos: [../some-repo]}   # any git URL / path, no provider API
```

Environment overrides:

| Variable | Purpose |
|---|---|
| `ORG_CODE_GRAPH_DB` | database path (overrides `database.path`) |
| `ORG_CODE_GRAPH_CACHE` | cache dir for mirrors and the embedding model (overrides `cache_dir`) |
| `ORG_CODE_GRAPH_CTAGS` | explicit Universal Ctags binary |
| `GITHUB_TOKEN` / `GITLAB_TOKEN` | provider tokens (or any name set in `token_env`) |

> **Store format:** the default is a Relate *directory* store, which lets read-only CLI commands (`search`, `overlap`,
> `status`) run while `serve`/`watch` hold the writer. A single-file `.rl` path also works but locks out every other
> process while open. To see one on disk, look at [`examples/demo-graph/graph/`](examples/demo-graph/) (toy) or
> unpack the [`corpus-v3`](https://github.com/AranduLabs/org-code-graph/releases/tag/corpus-v3) archive (`graph/`).

## CLI

| Command | |
|---|---|
| `org-code-graph init` | scaffold `org-code-graph.yaml` |
| `org-code-graph sync [--provider github --org acme] [--repo owner/name] [--only repo]` | one-shot incremental sync |
| `org-code-graph sync --reindex` | re-parse and re-embed every blob with the current parser (after upgrades, see below) |
| `org-code-graph watch [--interval 15m]` | periodic sync with diff logs |
| `org-code-graph search "retry failed payment" [--repo] [--language] [--topic] [--branches all\|main\|non-default]` | semantic search |
| `org-code-graph overlap "retry failed payment" [--repo] [--min-score 0.8] [--ignore-branch G] [--all-branches]` | similar work on feature branches |
| `org-code-graph show <symbol-id> [-C 3] [--max-lines 200]` | print one symbol's source from the local mirror (ids come from `search --json`) |
| `org-code-graph show --repo pallets/flask --path src/flask/app.py --name Flask.route [--branch B]` | same, by repo + path + qualified name |
| `org-code-graph calls <symbol-id> [--callers] [--callees] [--depth 1-3] [--branch B]` | call tree: what it calls (default) and/or who calls it; also `--repo --path --name` |
| `org-code-graph review --path . [--base main] [--fail-on removed-called]` | review your working tree (uncommitted + untracked files) vs. its merge-base |
| `org-code-graph review --repo acme/api --branch feat/x` | review an indexed branch vs. its merge-base (from the mirror, no checkout) |
| `org-code-graph duplicates [--repo] [--cross-repo] [--min-score 0.93] [--min-lines 6]` | consolidation candidates: copies, clones, look-alikes |
| `org-code-graph endpoints [PATH] [--method] [--repo] [--unmatched]` | who exposes an HTTP route and who calls it |
| `org-code-graph repos [--language] [--topic]` | discover repositories |
| `org-code-graph status` | counts + last sync |
| `org-code-graph viz [VIEW] [--repo] [--text] [-q CYPHER]` | interactive graph view in the browser (see below) |
| `org-code-graph serve [--sync-interval 15m]` | MCP stdio server (optionally syncing in-process) |
| `org-code-graph doctor [--download-model] [--download-grammars]` | check git, ctags, tree-sitter grammars, config, tokens, database and model |
| `org-code-graph export graph.tgz` / `import graph.tgz [--force]` | share an indexed database with a teammate |

All query commands take `--json`. Scores use Relate's cosine scale (0..1, **0.5 = unrelated**); with bge-small, real
overlaps score ≈ 0.85–0.95 and unrelated code ≈ 0.70–0.78, hence the `0.8` default.
Search and overlap return one result per symbol: the same function on several branches, or in several versions of
the file, is grouped into a single hit with a list of locations.

**Upgrading.** Files are content-addressed, so a normal `sync` never re-parses a file it has already indexed. When
an upgrade changes what the parser extracts (the database records an *index version*), `status`, `doctor` and every
command warn: run `org-code-graph sync --reindex` once (about as long as the first sync) to rebuild all symbols.
Index version 4 added body-aware embeddings, clone fingerprints and HTTP endpoints; version 5 recovers, with
tree-sitter, the C# methods Universal Ctags skips (actions whose parameters span lines with attributes and nullable
defaults: 15% of the methods of a real ASP.NET API).

**Code documented in Spanish (or any non-English language)?** Set a multilingual model before the first sync:
`embeddings: {model: sentence-transformers/paraphrase-multilingual-MiniLM-L12-v2}` (384 dims; any fastembed model
works). Changing the model later needs a new database, or `sync --reindex` when the dimension is unchanged.

## Sharing a database with a teammate

Indexing an organization the first time is the slow part. Instead of repeating it, a teammate can import your
database and only catch up on what changed. With the pallets org (11 repos, 27 branches, ~25k symbols) that is
**5 min 15 s from scratch vs. ~45 s with export → import → sync**.

```bash
# You — in your workspace, with `watch` / `serve` stopped
org-code-graph export acme-graph.tgz          # ~130 MB for 25k symbols

# Your teammate — in a new, empty folder
org-code-graph import acme-graph.tgz          # installs the database + creates org-code-graph.yaml with your sources
export GITHUB_TOKEN=ghp_...                   # their own token (never included in the export)
org-code-graph sync                           # clones the repos, re-parses only what changed since the export
```

The archive contains the graph and a manifest, not tokens or full source files. It does include repository, branch,
file and function names, signatures and docstrings, so share it only with people who have access to those repos.
**Full step-by-step guide, options and troubleshooting: [docs/SHARING.md](docs/SHARING.md).**

## Graph views

`org-code-graph viz` renders a query as a standalone interactive HTML page (drag, zoom, click a node to see its
properties), writes it to `.org-code-graph/viz/<view>.html` and opens it. Nodes are colored by type: Organization,
Repository, Branch, file, Symbol, Language and Topic.

| View | Shows |
|---|---|
| `org` | organizations → repositories → languages and topics (shared nodes = common ground) |
| `shared` | only the topics and languages used by two or more repos: how repos relate to each other |
| `branches` | every repository with its active branches; feature branches are labeled with their author |
| `wip` | work in progress: symbols that are new or modified on feature branches, with their branch, file and repo |
| `repo --repo X [--branch B]` | files, classes and methods of one branch of a repository |
| `search --text "…"` | where semantic search hits live: symbol → file → branch → repo → organization |
| `contracts [--repo X]` | HTTP endpoints with the symbols that expose and call them: the cross-repo dependencies |

```bash
org-code-graph viz wip
org-code-graph viz search --text "retry with exponential backoff"
org-code-graph viz -q "MATCH (o:Organization)-[w:OWNS]->(r)-[h:HAS_BRANCH]->(b) RETURN o, w, r, h, b"
org-code-graph viz --list
```

Custom queries go through the same read-only guard as the MCP `run_cypher` tool. Use `--out file.html --no-open` to
generate a page without opening it.

## MCP server (for coding agents)

| Tool | |
|---|---|
| `find_similar_implementations(query, top_k, repo, language, topic, include_feature_branches)` | semantic search: one hit per symbol with `id`, signature, short docstring, lines and branch/path locations |
| `check_branch_overlap(query, repo, …, min_score=0.8, include_long_lived_branches)` | symbols new or modified on other branches, with author, date and `new`/`modified` status |
| `get_symbol_source(id \| repo+path+name, branch, context, max_lines=200)` | the source of one symbol, read from the local bare mirror (`git cat-file`, no checkout) |
| `trace_calls(id \| repo+path+name, branch, direction=callees\|callers\|both, depth=1..3, max_nodes=60)` | call tree of one symbol on one branch, every node with its `id`; `ambiguous` / `external` names flagged |
| `get_repo_structure(repo, branch, path_prefix, detail, include_tests, max_files)` | files + symbols of a branch; `detail` = `files` \| `outline` (default, top-level only) \| `full` (methods nested) |
| `review_changes(path \| repo+branch, base, duplicate_min_score=0.92, overlap_min_score=0.92)` | symbol-level review of a working tree (uncommitted work included) or an indexed branch: changes, impact on callers outside the diff, duplicates, overlap, endpoint consumers |
| `find_consolidation_candidates(repo, min_score=0.93, min_lines=6, kinds, cross_repo_only)` | clusters of exact copies, clones and similar functions on the default branches, with a consolidation suggestion |
| `trace_endpoint(query, method, repo, all_branches, unmatched)` | HTTP routes: exposing symbol and consumers across repositories; `unmatched` = calls nobody serves |
| `discover_repos(language, topic)` | indexed repositories |
| `run_cypher(query, params)` | read-only Cypher: write clauses are rejected and the query runs in a transaction that is always rolled back |
| `trigger_sync(repo)`, `status()` | sync now; counts, last sync, index version and warnings |

Every tool takes `format`: `text` (default) is a terse, line-oriented rendering for LLMs (grouped by repo/file,
repo and path never repeated, empty fields omitted, full `id=` values, author/date only for non-default branches);
`json` is compact JSON (descriptions cut at 200 chars, at most 5 locations per hit plus `more_locations`). `get_symbol_source` needs the bare mirrors, so after `import` run `sync` once.

**Claude Code**

```bash
claude mcp add org-code-graph -- org-code-graph serve -c /abs/path/org-code-graph.yaml --sync-interval 15m
```

or `.mcp.json`:

```json
{ "mcpServers": { "org-code-graph": {
    "command": "/abs/path/.venv/bin/org-code-graph",
    "args": ["serve", "-c", "/abs/path/org-code-graph.yaml", "--sync-interval", "15m"] } } }
```

**Cursor** (`~/.cursor/mcp.json`): same `mcpServers` block as above.

**OpenCode** (`opencode.json`):

```json
{ "mcp": { "org-code-graph": { "type": "local", "enabled": true,
    "command": ["/abs/path/.venv/bin/org-code-graph", "serve", "-c", "/abs/path/org-code-graph.yaml"] } } }
```

### Using it from an agent

The server's instructions teach this workflow; it is also a good rule for CLAUDE.md / AGENTS.md:

1. **Before implementing**: `find_similar_implementations` with a one-line description, then
   `check_branch_overlap`. Reuse what exists; coordinate with the author of an overlapping branch.
2. **To understand code**: `get_symbol_source` on the result `id`s, then `trace_calls` on the same `id` to see what
   it uses (`callees`) and who uses it (`callers`, `depth` up to 3). Read more source only for the nodes that
   matter: every node carries its `id`. A method is a few hundred tokens; its file can be tens of thousands.
3. **Before committing, or to review a large diff**: `review_changes(path=".")` (or `repo` + `branch`). Read only
   the symbols it flags: a removed function still called elsewhere, a signature change with callers outside the
   diff, added code that duplicates an existing helper, an endpoint whose consumers live in another repo.
   To pay down existing duplication: `find_consolidation_candidates`. Across services: `trace_endpoint`.
4. **To orient**: `discover_repos` → `get_repo_structure` with `path_prefix` (e.g. `src/flask/`) and
   `detail="outline"` (`files` is cheapest) → `run_cypher` for aggregates, e.g.
   `MATCH (r:Repository)-[:HAS_BRANCH]->(b:Branch) WHERE NOT b.is_default RETURN b.author AS author, collect(r.full_name + ':' + b.name) AS branches`.

On the pallets org (11 repos, ≈4 chars/token), `format="text"` vs `json`: top-5 search ≈415 vs 730 tokens, an
overlap check ≈67 vs 142, the outline of `pallets/flask` ≈3,800 vs 6,100, `discover_repos` ≈480 vs 1,360, callees of
`TimestampSigner.unsign` ≈450 vs 700 and the 12 callers of werkzeug's `parse_cookie` ≈630 vs 870. `trace_calls`
answers in ≈10–20 ms (callers of `url_for` on flask `main`, depth 3).

### Review before you commit

`review` reads your working tree (staged, unstaged and untracked files) and compares it with the merge-base of the
default branch, so it works for code the agent has not pushed yet:

```text
$ org-code-graph review --path .
review acme/api  feat/drafts vs main (merge-base d9bfd9c88128)
2 files (+16 -6 lines, diff ≈267 tokens) -> 4 symbols: 1 added, 2 modified, 1 removed (1 signature)
impact (callers on the default branch):
  ! helper_format [removed] removed but still called: 1 outside diff
      <- build_report  src/api/report.py:4  id=…
  ! load_course [modified] signature changed: check call sites: 1 outside diff, 1 updated in diff
      <- build_report  src/api/report.py:4  id=…
duplicates (added code that already exists on a default branch):
  + retry_with_backoff  src/api/store.py:11
      = clone: acme/worker retry_call(fn, attempts, delay)  src/worker/retry.py:4  id=…
contracts:
  exposes GET /api/courses/{} [handler modified] get_course src/api/courses.py  ! consumers may be affected
      <- acme/web useCourse  src/hooks/useCourse.ts:1  id=…
symbols:
  src/api/store.py
    - function helper_format(x)  :8-10
    ~ function load_course(cid, drafts=False)  :1-5  was (cid)
    + function retry_with_backoff(operation, max_tries, wait_s)  :11-20
```

As a git hook (`.git/hooks/pre-commit`) or CI step, `--fail-on` turns findings into a non-zero exit:
`removed-called`, `signature-called`, `duplicate`, `overlap`, `endpoint-consumed`, `unmatched-call`.

```bash
#!/bin/sh
exec org-code-graph review -c ~/org-code-graph/org-code-graph.yaml --path . --fail-on removed-called --fail-on endpoint-consumed
```

Impact is computed against the indexed default branch (callers resolved by name, like `trace_calls`); duplicates
and overlap compare the added symbols with every repository of the index.

## Measuring the savings

```bash
python scripts/benchmark_tokens.py -c org-code-graph.yaml --auto 50 --reviews 10 --out bench.md
```

Samples documented functions as "find X, read it, see who uses it" tasks (the docstring's first sentence is the
query, the function the expected answer) and reports recall@1/@5, MRR and the tokens spent through the tools vs.
reading the whole files involved; then reviews the most recent feature branches and compares `review_changes` with
`git diff`. `--tasks tasks.yaml` adds your own queries (`- {query: "retry a failed charge", expect: retry_failed_charge}`).

## 2-minute demo

```bash
python3 scripts/make_demo.py demo                 # org "acme": payments, web, billing-worker
cd demo
org-code-graph sync                               # ~10s incl. first model download
org-code-graph sync                               # incremental: 6 branches unchanged, 0 blobs
org-code-graph overlap "retry a payment that failed"
#  ⚠ 0.890 retry_failed_charge … feat/charge-retries … new · Alice
org-code-graph viz search --text "retry with exponential backoff"
#  retry_with_backoff already exists on main of billing-worker,
#  while Alice writes retry_failed_charge on feat/charge-retries of payments
org-code-graph viz wip                            # all WIP on feature branches across the org
```

Then with the agent: register the MCP server pointing at `demo/org-code-graph.yaml` and ask
*"Add a helper that retries failed card charges with backoff to the payments service."* The agent calls
`check_branch_overlap` and `find_similar_implementations`: it finds Alice's `retry_failed_charge` on
`feat/charge-retries` (new, not on `main`) and the existing `retry_with_backoff` in billing-worker, and suggests
reusing them or coordinating with Alice instead of writing a third copy.

## Development

```
src/org_code_graph/
├── config.py              # YAML + env config
├── app.py                 # wiring shared by CLI and MCP, read-only Cypher guard
├── viz.py                 # preset graph views (neo4j-viz)
├── review.py              # review_changes: symbol-level diff, impact, duplicates, overlap, contracts
├── consolidate.py         # consolidation candidates (copies, clones, similar functions)
├── endpoints.py           # HTTP endpoint map across repositories
├── db/                    # Relate worker-thread client, schema, Cypher queries
├── parsing/               # Universal Ctags + docstrings, tree-sitter calls, HTTP contracts, fastembed embeddings
├── git/                   # bare mirrors + GitHub/GitLab providers
├── sync/                  # incremental engine, blob indexer, sources, scheduler
├── cli/main.py            # Typer CLI (`org-code-graph`)
├── mcp/server.py          # MCP stdio server
└── mcp/render.py          # terse text rendering of tool results
tests/                     # one suite per phase + temp multi-branch git repo fixture
scripts/make_demo.py       # demo organization generator
examples/demo-graph/       # committed toy Relate store (the real one is the corpus-v3 release)
scripts/benchmark_tokens.py  # tokens + retrieval quality on your indexed org
install.sh                 # macOS/Linux installer
```

```bash
uv venv -p 3.12 && uv pip install -e '.[dev]'   # dev env with pytest/respx
pytest -q                 # full suite (the `slow` test downloads the embedding model)
pytest -q -m "not slow"
```

Implementation notes and the validation of the original plan against relate-db 1.5.0 are in
[`docs/PLAN_VALIDATION.md`](docs/PLAN_VALIDATION.md).

## Benchmarks

* [`bench/TOKENS_corpus.md`](bench/TOKENS_corpus.md): tokens and retrieval quality on the public corpus,
  produced by [`scripts/benchmark_tokens.py`](#measuring-the-savings) (`--auto 50 --reviews 10`). On reviews,
  `review_changes` returns *more* tokens than `git diff` for these small branches: its value is the information a
  diff does not have (callers outside the diff, duplicates, overlapping branches, endpoint consumers), not size.
* [`bench/AGENT_AB.md`](bench/AGENT_AB.md): real Claude Code runs (`claude -p`, Sonnet) on 10 gold-labelled tasks, with vs without the MCP server, isolated settings, 2 repetitions, plus a codebase-memory-mcp arm. Script: [`bench/agent_ab.py`](bench/agent_ab.py).
* [`bench/RESULTS.md`](bench/RESULTS.md): gold-labelled queries against grep/ctags baselines (BENCH-1 retrieval,
  BENCH-2 branch overlap, BENCH-3 branch-only coverage), with the product findings and limitations they revealed.
  Reproduce with [`bench/REPRODUCE.md`](bench/REPRODUCE.md).

## Built with

**Relate is the reason this project exists.** Three capabilities make the all-branches architecture practical,
and each is only possible because Relate is embedded:

1. **Content-addressed file blobs** — `(:Branch)-[:CONTAINS_FILE {path}]->(:FileBlob {sha})`. A file unchanged
   across 40 branches is one node, parsed and embedded once. Without this, indexing every branch would be 40× the
   work — impractical without a server.
2. **Vector + graph in one Cypher query** — `overlap` finds semantically similar symbols, then the graph filters
   to only those *not on the default branch*. That's a single query mixing embeddings with graph patterns.
3. **Zero infrastructure** — one local directory, no server, no API keys, no signup. Judges can clone, install,
   and run the full corpus on their laptop.

**Relate capabilities used** (`relate-db` 1.5.0, embedded Python API): property graph with uniqueness constraints and
range indexes; vector index + `SEARCH … IN (VECTOR INDEX …) SCORE AS score` combined with graph patterns,
`EXISTS {}` subqueries and aggregations in a single Cypher query; full-text index (`symbol_text`); transactions
(atomic blob batches and branch updates, always-rolled-back reads for `run_cypher`); directory store with concurrent read-only
connections; graph results rendered with `neo4j-viz`.

**Third-party tools and libraries:** Universal Ctags (symbols), tree-sitter via `tree-sitter-language-pack` (calls),
fastembed with `BAAI/bge-small-en-v1.5` (local embeddings, no API), the MCP Python SDK, Typer + Rich (CLI), httpx
(GitHub / GitLab REST APIs), PyYAML, git, uv. No LLM or paid service is called at runtime.

**AI tools used to build it:** the project was developed with Claude Code (Anthropic) as the main coding
assistant: an implementation plan was written as a prompt and executed phase by phase, with the human author
reviewing, testing against real organizations and directing each change. The benchmark corpus orgs (Heliora-Labss, vireo-health1) are fictional and were generated
for this project. All code was written during the contest period (first commit 2026-12-03).

## License

[Apache-2.0](LICENSE). Relate is a product of Neo4j, Inc., used here under its Apache-2.0 license; this project is
not affiliated with or endorsed by Neo4j.

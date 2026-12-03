# org-code-graph

**Multi-repo, multi-branch code intelligence for developers (CLI) and AI coding agents (MCP), built on [Relate](https://relatedb.ai/).**

org-code-graph mirrors every repository of your GitHub orgs / GitLab groups, indexes **all active branches** (not just `main`),
extracts functions, classes and methods with signatures and docstrings (Universal Ctags) and what each one calls
(tree-sitter), embeds them locally
(fastembed, `BAAI/bge-small-en-v1.5`) and stores graph + vector + full-text indexes in a local Relate store.

It answers two questions before anyone writes new code:

1. **"Does this already exist somewhere?"** → `find_similar_implementations` / `org-code-graph search`
2. **"Is a colleague already building this on another branch?"** → `check_branch_overlap` / `org-code-graph overlap`

and helps agents understand code without reading whole files: one symbol's source (`get_symbol_source`) and its call
tree, what it uses and who uses it (`trace_calls`).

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
* **Calls resolved at query time:** each `Symbol` stores the plain names it calls (`calls`, from tree-sitter: `f()`,
  `obj.m()` → `m`, `pkg.Func()` → `Func`, `new Foo()` → `Foo`; attributed to the innermost enclosing symbol).
  Symbols are shared by blob across branches and repos, so there are no stored CALLS edges: `trace_calls` resolves
  names against the definitions of one branch (same file first; `ambiguous` when a name is defined several times;
  `external` when it is not defined on the branch). Name-based, so dynamic dispatch and same-named methods of
  unrelated classes are approximations. Languages: Python, JavaScript, TypeScript/TSX, Go, Java (well covered);
  Rust, Ruby, PHP, Kotlin, C, C++, C# (best effort). Grammars come from `tree-sitter-language-pack`
  (downloaded once; `install.sh` pre-fetches them); without a grammar a file just has no call data.

### Graph schema

```
(:Organization)-[:OWNS]->(:Repository)-[:HAS_BRANCH]->(:Branch)-[:CONTAINS_FILE {path}]->(:FileBlob)-[:DEFINES]->(:Symbol)
(:Symbol)-[:CHILD_OF]->(:Symbol)                       (method -> class)
(:Symbol {calls: [names]})                             (resolved to definitions by trace_calls)
(:Repository)-[:USES_LANGUAGE {percentage, bytes}]->(:ProgrammingLanguage)<-[:WRITTEN_IN]-(:FileBlob)
(:Repository)-[:HAS_TOPIC {source: provider|inferred}]->(:Topic)
```

Unique constraints on every node id. Vector index `symbol_embedding` (384 dims, cosine), full-text index
`symbol_text` (name, description) and range index `symbol_name`. Queries use Relate's `SEARCH … IN (VECTOR INDEX … FOR $v LIMIT $k) SCORE AS score`.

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
> process while open.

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
3. **To orient**: `discover_repos` → `get_repo_structure` with `path_prefix` (e.g. `src/flask/`) and
   `detail="outline"` (`files` is cheapest) → `run_cypher` for aggregates, e.g.
   `MATCH (r:Repository)-[:HAS_BRANCH]->(b:Branch) WHERE NOT b.is_default RETURN b.author AS author, collect(r.full_name + ':' + b.name) AS branches`.

On the pallets org (11 repos, ≈4 chars/token), `format="text"` vs `json`: top-5 search ≈415 vs 730 tokens, an
overlap check ≈67 vs 142, the outline of `pallets/flask` ≈3,800 vs 6,100, `discover_repos` ≈480 vs 1,360, callees of
`TimestampSigner.unsign` ≈450 vs 700 and the 12 callers of werkzeug's `parse_cookie` ≈630 vs 870. `trace_calls`
answers in ≈10–20 ms (callers of `url_for` on flask `main`, depth 3).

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
├── db/                    # Relate worker-thread client, schema, Cypher queries
├── parsing/               # Universal Ctags + docstrings, tree-sitter calls, fastembed embeddings
├── git/                   # bare mirrors + GitHub/GitLab providers
├── sync/                  # incremental engine, blob indexer, sources, scheduler
├── cli/main.py            # Typer CLI (`org-code-graph`)
├── mcp/server.py          # MCP stdio server
└── mcp/render.py          # terse text rendering of tool results
tests/                     # one suite per phase + temp multi-branch git repo fixture
scripts/make_demo.py       # demo organization generator
install.sh                 # macOS/Linux installer
```

```bash
uv venv -p 3.12 && uv pip install -e '.[dev]'   # dev env with pytest/respx
pytest -q                 # full suite (the `slow` test downloads the embedding model)
pytest -q -m "not slow"
```

Implementation notes and the validation of the original plan against relate-db 1.5.0 are in
[`docs/PLAN_VALIDATION.md`](docs/PLAN_VALIDATION.md).

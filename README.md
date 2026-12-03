# org-code-graph

**Multi-repo, multi-branch code intelligence for developers (CLI) and AI coding agents (MCP), built on [Relate](https://relatedb.ai/).**

org-code-graph mirrors every repository of your GitHub orgs / GitLab groups, indexes **all active branches** (not just `main`),
extracts functions, classes and methods with signatures and docstrings (Universal Ctags), embeds them locally
(fastembed, `BAAI/bge-small-en-v1.5`) and stores graph + vector + full-text indexes in a local Relate store.

It answers two questions before anyone writes new code:

1. **"Does this already exist somewhere?"** → `find_similar_implementations` / `org-code-graph search`
2. **"Is a colleague already building this on another branch?"** → `check_branch_overlap` / `org-code-graph overlap`

## How it works

```
GitHub / GitLab API ──► repos, languages, topics
        │
git clone --bare (refs/heads only) ──► for-each-ref / ls-tree / cat-file --batch   (no checkouts)
        │
only NEW blob SHAs ──► ctags (batched) ──► docstrings/comments ──► fastembed ──► Relate
```

* **Content-deduplicated:** branches point to `FileBlob {sha}` nodes; a file unchanged across 40 branches is parsed and
  embedded once. Re-syncs skip branches whose head commit did not move, prune deleted branches and orphaned blobs.
* **Overlap = new or modified work:** a symbol counts as overlap when it is reachable from a non-default branch and no
  symbol with the same body hash exists on the repo's default branch. Each hit is tagged `new` or `modified`, with the
  branch, its author and the date of its last commit.

### Graph schema

```
(:Organization)-[:OWNS]->(:Repository)-[:HAS_BRANCH]->(:Branch)-[:CONTAINS_FILE {path}]->(:FileBlob)-[:DEFINES]->(:Symbol)
(:Symbol)-[:CHILD_OF]->(:Symbol)                       (method -> class)
(:Repository)-[:USES_LANGUAGE {percentage, bytes}]->(:ProgrammingLanguage)<-[:WRITTEN_IN]-(:FileBlob)
(:Repository)-[:HAS_TOPIC {source: provider|inferred}]->(:Topic)
```

Unique constraints on every node id. Vector index `symbol_embedding` (384 dims, cosine) and full-text index
`symbol_text` (name, description). Queries use Relate's `SEARCH … IN (VECTOR INDEX … FOR $v LIMIT $k) SCORE AS score`.

## Setup

Requirements: Python 3.11+, git, **Universal Ctags** (`brew install universal-ctags` / `apt install universal-ctags`; on
macOS the BSD `ctags` on PATH is skipped automatically).

```bash
git clone git@github.com:AranduLabs/org-code-graph.git && cd org-code-graph
uv venv -p 3.11 && uv pip install -e '.[dev]'    # or: pip install -e '.[dev]'
org-code-graph init                              # writes org-code-graph.yaml
export GITHUB_TOKEN=...  GITLAB_TOKEN=...        # read access to the repos (private repos need it)
org-code-graph sync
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
  - {provider: local, repos: [../some-repo]}   # any git URL / path, no provider API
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
| `org-code-graph watch [--interval 15m]` | periodic sync with diff logs |
| `org-code-graph search "retry failed payment" [--repo] [--language] [--topic] [--branches all\|main\|non-default]` | semantic search |
| `org-code-graph overlap "retry failed payment" [--repo] [--min-score 0.8]` | similar work on other branches |
| `org-code-graph repos [--language] [--topic]` | discover repositories |
| `org-code-graph status` | counts + last sync |
| `org-code-graph serve [--sync-interval 15m]` | MCP stdio server (optionally syncing in-process) |

All query commands take `--json`. Scores use Relate's cosine scale (0..1, **0.5 = unrelated**); with bge-small, real
overlaps score ≈ 0.85–0.95 and unrelated code ≈ 0.70–0.78, hence the `0.8` default.

## MCP server (for coding agents)

Tools: `discover_repos`, `find_similar_implementations`, `check_branch_overlap`, `get_repo_structure`,
`trigger_sync`, `run_cypher` (read-only: write clauses are rejected and the query runs in a transaction that is
always rolled back), `status`.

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

Suggested agent rule (CLAUDE.md / AGENTS.md): *"Before implementing a new function, call `find_similar_implementations`
and `check_branch_overlap` with a one-line description of it; reuse or coordinate instead of duplicating."*

## 2-minute demo

```bash
python scripts/make_demo.py demo                  # 2 repos; Alice & Dave have WIP feature branches
org-code-graph sync -c demo/org-code-graph.yaml   # ~10s incl. first model download
org-code-graph sync -c demo/org-code-graph.yaml   # incremental: 4 branches unchanged, 0 blobs
org-code-graph search "format money as currency" -c demo/org-code-graph.yaml
org-code-graph overlap "retry a payment that failed" -c demo/org-code-graph.yaml
#  ⚠ possible overlap … retry_failed_charge … feat/charge-retries … new · Alice
```

Then with the agent: register the MCP server pointing at `demo/org-code-graph.yaml` and ask
*"Add a helper that retries failed card charges with backoff to the payments service."* The agent calls
`check_branch_overlap`, finds `retry_failed_charge` on Alice's `feat/charge-retries` branch (new, not on `main`),
and suggests building on it or coordinating with Alice instead of writing a duplicate.

## Development

```
src/org_code_graph/
├── config.py              # YAML + env config
├── app.py                 # wiring shared by CLI and MCP, read-only Cypher guard
├── db/                    # Relate worker-thread client, schema, Cypher queries
├── parsing/               # Universal Ctags + docstrings, fastembed embeddings
├── git/                   # bare mirrors + GitHub/GitLab providers
├── sync/                  # incremental engine, blob indexer, sources, scheduler
├── cli/main.py            # Typer CLI (`org-code-graph`)
└── mcp/server.py          # MCP stdio server
tests/                     # one suite per phase + temp multi-branch git repo fixture
scripts/make_demo.py       # demo organization generator
```

```bash
pytest -q                 # full suite (the `slow` test downloads the embedding model)
pytest -q -m "not slow"
```

Implementation notes and the validation of the original plan against relate-db 1.5.0 are in
[`docs/PLAN_VALIDATION.md`](docs/PLAN_VALIDATION.md).

# CodeGraph — Master Prompt & Implementation Plan

We are building **CodeGraph**, a multi-repo, multi-branch Code Intelligence Graph for both **developers (CLI)** and **AI coding agents (MCP)**, built on **Relate by Neo4j** (`https://relatedb.ai/`) for a hackathon ending **December 11**.

Execute this project end-to-end following the architecture, schema, and phased implementation plan below. Complete each phase with working code and automated tests before moving to the next.

---

## Core Objective

Ingest one-to-many repositories from **GitHub** and **GitLab** (organizations, groups, or explicit repo lists), index **all active branches** (not just `main`), extract functions, classes, methods, signatures, and docstrings using **Universal Ctags**, compute local vector embeddings, and store the graph + vector indexes in a local Relate `.rl` database.

The system must **stay periodically updated** via fast incremental syncs so developers and coding agents can query existing implementations and detect overlapping work happening on other branches before writing new code.

---

## Technical Stack & Constraints

- **Language:** Python 3.11+ (`pyproject.toml`, `typer` for CLI, `mcp` SDK for MCP server, `httpx` for APIs, `pyyaml` for config, `pytest` for tests).
- **Graph Database:** Relate (`relate-db` Python package) backed by a local `.rl` file.
  - **CRITICAL:** Follow Relate's Cypher dialect (`https://relatedb.ai/docs/llms.txt` and `https://relatedb.ai/docs/reference/cypher/differences-from-neo4j/`).
  - Use `CREATE VECTOR INDEX` and `SEARCH ... IN (VECTOR INDEX ... FOR $vector LIMIT $k) SCORE AS score`. Do **NOT** use deprecated Neo4j `db.index.vector.*` procedures.
- **Code Parsing:** Universal Ctags (`ctags --output-format=json --fields=+nKSz`) via subprocess. Read the target file blob at the reported line numbers to extract docstrings or leading comments as `description`.
- **Embeddings:** Local, zero-cost embeddings via `fastembed` (`BAAI/bge-small-en-v1.5`, 384 dims, normalized).
- **Git Providers & Mirroring:**
  - Provider abstraction supporting **GitHub** (REST API via `GITHUB_TOKEN`) and **GitLab** (REST API via `GITLAB_TOKEN`).
  - Maintain local bare/mirror clones in a cache directory (e.g., `.codegraph/repos/`) and read file contents via `git ls-tree` / `git cat-file` so we never need to checkout branches to disk.

---

## Graph Schema (Content-Deduplicated & Enriched)

Unchanged files and symbols across branches MUST share the same `FileBlob` and `Symbol` nodes:

### Nodes
- `(:Organization {id, name, provider})`
- `(:Repository {id, name, full_name, url, default_branch, description, last_synced_at})`
- `(:Branch {id, name, commit_sha, is_default, updated_at, author})`
- `(:FileBlob {sha, language})`
- `(:Symbol {id, name, kind, signature, scope, start_line, end_line, description, embedding})`
- `(:ProgrammingLanguage {name})`
- `(:Topic {name})`

### Relationships
- `(:Organization)-[:OWNS]->(:Repository)`
- `(:Repository)-[:HAS_BRANCH]->(:Branch)`
- `(:Branch)-[:CONTAINS_FILE {path}]->(:FileBlob)`
- `(:FileBlob)-[:DEFINES]->(:Symbol)`
- `(:Symbol)-[:CHILD_OF]->(:Symbol)` (e.g., method -> class)
- `(:Repository)-[:USES_LANGUAGE {percentage, bytes}]->(:ProgrammingLanguage)` (normalize GitHub byte counts and GitLab percentages to 0-100)
- `(:FileBlob)-[:WRITTEN_IN]->(:ProgrammingLanguage)` (from Ctags language)
- `(:Repository)-[:HAS_TOPIC {source}]->(:Topic)` (lowercase tags; `source`: `"provider"` or `"inferred"`)

### Indexes & Constraints
- Unique constraints on: `Organization.id`, `Repository.id`, `Branch.id`, `FileBlob.sha`, `Symbol.id`, `ProgrammingLanguage.name`, `Topic.name`.
- Vector index on `Symbol.embedding` (384 dims, cosine).
- Full-text index on `Symbol.name` and `Symbol.description`.

---

## Target Project Structure

```text
codegraph/
├── pyproject.toml
├── codegraph.example.yaml
├── README.md
├── src/codegraph/
│   ├── __init__.py
│   ├── config.py              # YAML + env var config loader
│   ├── db/
│   │   ├── client.py          # Relate connection, thread/lock-safe wrapper, transactions
│   │   ├── schema.py          # Constraints, vector & fulltext index setup
│   │   └── queries.py         # Reusable Cypher queries (upsert, prune, vector search, overlap)
│   ├── parsing/
│   │   ├── ctags.py           # Universal Ctags runner + docstring/comment extractor
│   │   └── embeddings.py      # fastembed wrapper (batching + normalization)
│   ├── git/
│   │   ├── mirror.py          # Bare clone, git fetch --all --prune, ls-tree, cat-file
│   │   └── providers/
│   │       ├── base.py        # Abstract Provider interface
│   │       ├── github.py      # GitHub REST client (repos, languages, topics)
│   │       └── gitlab.py      # GitLab REST client (projects, languages, topics)
│   ├── sync/
│   │   ├── engine.py          # Incremental SHA-deduplicated sync & pruning logic
│   │   └── scheduler.py       # Periodic background sync loop (for watch & serve)
│   ├── cli/
│   │   └── main.py            # Typer CLI (init, sync, watch, search, overlap, status, serve)
│   └── mcp/
│       └── server.py          # MCP stdio server + tool definitions
└── tests/
    ├── fixtures/              # Helper to generate temp multi-branch git repos
    ├── test_phase1_core.py
    ├── test_phase2_multibranch.py
    ├── test_phase3_sync_providers.py
    └── test_phase4_cli_mcp.py
```

---

## Full Step-by-Step Implementation Plan

### Phase 0: Environment Verification & Project Scaffolding
1. Verify `python3` (3.11+), `git`, and `ctags` (confirm Universal Ctags supports `--output-format=json`).
2. Initialize `pyproject.toml` and install dependencies (`relate-db`, `fastembed`, `typer`, `rich`, `httpx`, `pyyaml`, `mcp`, `pytest`).
3. Run a quick smoke test against `relate-db` to confirm exact Cypher syntax for `CREATE CONSTRAINT`, `CREATE VECTOR INDEX`, `CREATE FULLTEXT INDEX`, and `SEARCH ... IN (VECTOR INDEX ... FOR $vector LIMIT $k) SCORE AS score`, as well as read/write locking behavior on `.rl` files.

### Phase 1: Core Engine (Local Git + Ctags + Embeddings + Relate)
1. **Relate DB Layer (`db/client.py`, `db/schema.py`):**
   - Implement DB initialization, schema/index creation (idempotent), and thread-safe read/write access (use a `threading.RLock` around write transactions so concurrent reads/writes in the same process are safe).
2. **Ctags & Docstring Extractor (`parsing/ctags.py`):**
   - Implement a function that takes a file's raw bytes + filename, runs `ctags --output-format=json --fields=+nKSz` (via a temp file with the right extension so Ctags detects the language), and parses functions, classes, methods, signatures, scopes, and line ranges.
   - Extract docstrings/leading comments using `start_line`/`end_line` to populate `Symbol.description`.
   - Build an embedding text representation combining `kind`, `scope`, `name`, `signature`, and `description`.
3. **Embeddings (`parsing/embeddings.py`):**
   - Implement batched local embedding generation using `fastembed` (`BAAI/bge-small-en-v1.5`, 384 dims).
4. **Verification (`tests/test_phase1_core.py`):**
   - Test parsing Python and JS/TS files, embedding generation, upserting into a temp `.rl` DB, and executing a `SEARCH` vector query that returns the expected top-K symbols.

### Phase 2: Multi-Branch SHA Deduplication & Graph Enrichment
1. **Git Mirror & Plumbing (`git/mirror.py`):**
   - Implement `ensure_mirror(url, path)` (`git clone --mirror` or `git fetch --all --prune`).
   - Implement `list_branches(repo_path)` returning branch name, `commit_sha`, `updated_at`, `author`, and `is_default`.
   - Implement `list_tree_blobs(repo_path, commit_sha)` using `git ls-tree -r` (filtering out binary/vendored/lock files like `node_modules/`, `.git/`, `*.lock`, `*.min.js`).
   - Implement `read_blob(repo_path, blob_sha)` using `git cat-file -p <sha>`.
2. **Deduplicated Ingestion (`sync/engine.py`):**
   - Before running Ctags/embeddings, query Relate for existing `FileBlob.sha` values.
   - Only parse and embed **new `FileBlob` SHAs**.
   - Upsert `Branch`, `CONTAINS_FILE {path}`, `FileBlob`, `DEFINES`, `Symbol`, and `CHILD_OF` relationships.
3. **Metadata Enrichment (`ProgrammingLanguage` & `Topic`):**
   - Link `(:FileBlob)-[:WRITTEN_IN]->(:ProgrammingLanguage)` from Ctags output.
   - Support upserting `(:Repository)-[:USES_LANGUAGE {percentage, bytes}]->(:ProgrammingLanguage)` and `(:Repository)-[:HAS_TOPIC {source}]->(:Topic)`.
4. **Core Queries (`db/queries.py`):**
   - `find_similar_implementations(vector, top_k, repo?, language?, topic?, include_feature_branches=True)`
   - `check_branch_overlap(vector, top_k, repo?, language?, topic?)` — specifically returns matching symbols present on non-default branches with branch name, author, `updated_at`, and score.
   - `discover_repos(language?, topic?)` and `get_repo_structure(repo, branch?)`.
5. **Verification (`tests/test_phase2_multibranch.py`):**
   - Create a temporary git repo with `main` and a feature branch `feat/payment-retry` that adds a new function while leaving other files unchanged.
   - Assert unchanged `FileBlob`s are parsed/embedded **only once**.
   - Assert `check_branch_overlap` detects the function on `feat/payment-retry` with the right author and branch metadata.

### Phase 3: GitHub/GitLab Providers, Incremental Sync & Periodic Scheduler
1. **Config (`config.py`, `codegraph.example.yaml`):**
   - Define YAML schema for `database.path`, `cache_dir`, `sync.interval_minutes`, and `sources` (list of GitHub orgs/users, GitLab groups/users, or explicit repo URLs, with token env var names).
2. **Providers (`git/providers/github.py`, `git/providers/gitlab.py`):**
   - **GitHub:** List org/user repos (with pagination), fetch `/repos/{owner}/{repo}/languages` (convert bytes to 0–100 `percentage`), and read `topics` + `description`. Support token auth for private repos.
   - **GitLab:** List group/user projects (with pagination), fetch `/projects/:id/languages` (already percentages), and read `topics` + `description`. Support token auth for private repos.
3. **Incremental Sync & Pruning (`sync/engine.py`):**
   - Skip branches whose `commit_sha` has not changed since the last sync.
   - Prune branches deleted from remote.
   - Clean up orphaned `FileBlob` and `Symbol` nodes no longer referenced by any branch.
   - Return a structured `SyncReport` (repos checked, branches updated/pruned, new blobs indexed, duration).
4. **Periodic Scheduler (`sync/scheduler.py`):**
   - Implement a clean background thread/async loop that runs incremental sync every `N` minutes without crashing the process on transient network errors.
5. **Verification (`tests/test_phase3_sync_providers.py`):**
   - Mock GitHub and GitLab API responses to test pagination, language percentage normalization, and topic ingestion.
   - Test incremental sync: add a commit to a branch, delete another branch, re-run sync, and assert only the new blob is indexed and the deleted branch is pruned.

### Phase 4: Developer CLI, Agent MCP Server & Hackathon Demo
1. **Developer CLI (`cli/main.py`):**
   - `codegraph init` — scaffolds `codegraph.yaml`.
   - `codegraph sync [--config codegraph.yaml] [--provider github|gitlab --org <name>]` — one-shot incremental sync with Rich progress/summary table.
   - `codegraph watch [--config codegraph.yaml --interval 15m]` — continuous periodic sync with concise diff logs.
   - `codegraph search "<query>" [--repo ...] [--language ...] [--topic ...] [--branches all|main|non-default]` — formatted terminal output.
   - `codegraph overlap "<query>" [--repo ...]` — quick developer check for similar work on active feature branches.
   - `codegraph status [--db ./codegraph.rl]` — DB stats (orgs, repos, branches, blobs, symbols, languages, topics, last sync).
   - `codegraph serve [--config codegraph.yaml] [--db ./codegraph.rl] [--sync-interval 15m]` — starts MCP stdio server with optional in-process periodic sync.
2. **Agent MCP Server (`mcp/server.py`):**
   - Expose these MCP tools with clear descriptions and structured JSON/markdown responses:
     - `discover_repos(language?, topic?)`
     - `find_similar_implementations(query, top_k=10, repo?, language?, topic?, include_feature_branches=True)`
     - `check_branch_overlap(query, repo?, language?, topic?)`
     - `get_repo_structure(repo, branch?)`
     - `trigger_sync(repo?)`
     - `run_cypher(query)` (read-only guard: reject write clauses like `CREATE`, `MERGE`, `DELETE`, `SET`, `DROP`)
3. **Verification & Demo (`tests/test_phase4_cli_mcp.py`, `README.md`):**
   - Test CLI commands and MCP tool handlers end-to-end against a seeded `.rl` database.
   - Write a concise `README.md` with setup instructions, MCP client configuration snippet (for Claude Code / OpenCode / Cursor), and a 2-minute demo script showing an agent detecting overlapping work on a colleague's feature branch.

---

## Execution Rule

Start with **Phase 0** immediately. After completing each phase, run `pytest` to verify all tests pass, report a brief status summary, and proceed directly to the next phase until all 4 phases are complete.
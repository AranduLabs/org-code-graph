# Plan validation (Phase 0 findings)

Verified against `relate-db` 1.5.0, Universal Ctags 6.2.1, Python 3.11 on 2026-12-03.
The master plan (`codegraph_master_prompt.md`) holds, with the adjustments below.

## Confirmed as written
- `CREATE CONSTRAINT <name> IF NOT EXISTS FOR (n:L) REQUIRE n.p IS UNIQUE`
- `CREATE VECTOR INDEX <name> IF NOT EXISTS FOR (s:Symbol) ON (s.embedding) OPTIONS {indexConfig: {`vector.dimensions`: 384, `vector.similarity_function`: 'cosine'}}`
- `CREATE FULLTEXT INDEX <name> IF NOT EXISTS FOR (s:Symbol) ON EACH [s.name, s.description]`
- `MATCH (s:Symbol) SEARCH s IN (VECTOR INDEX sym_emb FOR $v LIMIT $k) SCORE AS score ...` works with params,
  and can be followed by `WITH s, score WHERE ...` for post-filtering.
- `UNWIND $rows AS r MERGE ... SET ...` batching, `autocommit=False` + `commit()/rollback()`.
- Universal Ctags JSON output, multi-file per invocation (each tag carries `path`).

## Adjustments (deviations from the master plan)

| # | Plan said | Reality | Decision |
|---|-----------|---------|----------|
| 1 | `threading.RLock` around a shared connection | A connection is bound to the thread that opened it (`ProgrammingError: WrongThread`) and a **second connection in the same process fails with `storage locked`** | `db/client.py` runs a single **DB worker thread** that owns the only connection; callers submit work through a queue (sync + async-friendly). |
| 2 | Local `.rl` file | A `.rl` file is exclusive: no other process can even read while a writer (e.g. `serve`/`watch`) holds it. A **directory store** allows `read_only=True` readers from other processes alongside the writer | Default DB path is a directory store (`.org-code-graph/graph`). `.rl` paths still work. Read-only CLI commands fall back to `read_only=True` when the store is locked. |
| 3 | `--fields=+nKSz` | No end line without `e` | Use `--fields=+nKSze --extras=-F`. When `end` is missing (e.g. TS), fall back to next-sibling start / start line. Signature missing for TS → derive from `pattern`. |
| 4 | Ctags per file via temp file | One subprocess per file is slow for orgs | Write a batch of new blobs into a temp dir (keeping extensions) and run ctags once per batch. |
| 5 | Vector search filtered by repo/language/topic | `WHERE` inside `SEARCH` only allows the index's `WITH [...]` properties; Symbols are deduped across repos, so repo is not a Symbol property | Over-fetch (`k * oversample`) then filter via graph traversal after `SEARCH`. |
| 6 | `check_branch_overlap` = symbols on non-default branches | Because of SHA dedup, unchanged symbols on a feature branch are the *same* nodes as on `main` → every result would "overlap" | Overlap = symbol reachable from a non-default branch **and not** from the repo's default branch. |
| 7 | `git clone --mirror` | GitHub mirrors pull `refs/pull/*` (heavy) | `git clone --bare` + fetch refspec `+refs/heads/*:refs/heads/*` with `--prune`. |
| 8 | Cosine score | Relate returns cosine in 0..1 (0.5 = orthogonal) | Thresholds expressed in Relate's scale; documented in README. |
| 9 | `ctags` on PATH | macOS ships BSD ctags first on PATH | `ctags` binary resolved via config/`ORG_CODE_GRAPH_CTAGS`, else first one whose `--version` says "Universal Ctags". |
| 10 | Lists in properties | Lists cannot hold `null` or mixed types | Sanitize properties before writes. |
| 11 | Index ctags `namespace` kinds | Python `import typing as t` is reported as `namespace` with a `nameref` (`module:typing`): aliases became symbols, with an inferred end line and the next class's docstring | Drop tags with a `nameref`, a non-`def` role or an `import`/`from` pattern in every language. The store records an index version (`(:OrgCodeGraphMeta {key:'index'}).version`); older stores warn and `sync --reindex` re-parses every referenced blob, since content-addressed blobs are never re-parsed otherwise. |
| 12 | Store `CALLS` edges between symbols | Symbols are content-addressed and shared across branches/repos, so a call from one blob resolves to different definitions on different branches | Store only the callee names on each Symbol (`calls`, a string list) and resolve per branch at query time. Relate supports `CREATE INDEX <name> IF NOT EXISTS FOR (s:Symbol) ON (s.name)` (RANGE, shows in `SHOW INDEXES`), `$x IN s.calls` and `any(n IN $names WHERE n IN s.calls)` on list properties, and list comprehensions in `RETURN`. On pallets (24.5k symbols), callers of a 41-caller function on flask `main` scan the branch in ≈10 ms; depth 3 ≈20 ms. Empty lists are not stored (property omitted). |

## Identity scheme
- `Organization.id` = `{provider}:{org}`; `Repository.id` = `{provider}:{full_name}`; `Branch.id` = `{repo_id}@{branch}`
- `FileBlob.sha` = git blob sha; `Symbol.id` = `{blob_sha}:{kind}:{scope}:{name}:{start_line}` (content-addressed → shared across branches/repos)

## Commit cadence
One commit + push to `main` per completed phase (tests green).

# Sharing an indexed database

Indexing an organization the first time is the slow part: every file of every branch is parsed and embedded.
Once one person has done it, the rest of the team can **import that database and only catch up on what changed**.

Real example (the [pallets](https://github.com/pallets) org: 11 repos, 27 branches, ~25,000 symbols, MacBook M-series):

| | Index from scratch | Import a teammate's export |
|---|---|---|
| Time until the graph is ready | **5 min 15 s** | export 6 s + import 3 s |
| First `sync` afterwards | — | **33 s** (clones the repos, 0 files re-parsed) |
| Size to share | — | 129 MB `.tgz` |

---

## In short

```bash
# Person who already has the database
org-code-graph export acme-graph.tgz

# Teammate (in a new, empty folder)
org-code-graph import acme-graph.tgz
export GITHUB_TOKEN=ghp_...            # their own token
org-code-graph sync
```

That's it. The steps below explain each command, what to expect, and what to do when something goes wrong.

---

## 1. Export (the person who already has the database)

**Before you start**

- Run the command **in the folder that has your `org-code-graph.yaml`** (or pass `-c path/to/org-code-graph.yaml`).
- **Stop `org-code-graph watch` and `org-code-graph serve`** (and any agent that launched `serve` through MCP) for this
  workspace. Export refuses to run while another process is writing to the database, so the copy is never half-written.
- Optional: run `org-code-graph sync` first so the export is as fresh as possible.

**Run**

```bash
org-code-graph export acme-graph.tgz
```

Output:

```
wrote acme-graph.tgz (128.9 MB): 11 repos, 27 branches, 24986 symbols · model BAAI/bge-small-en-v1.5
Your teammate runs: org-code-graph import acme-graph.tgz then org-code-graph sync (with their own token).
```

**Send the file** through whatever your team uses for internal files (shared drive, internal bucket, etc.).

> **It contains information about your code.** The archive holds repository names, branch names and authors, file
> paths, function/class names, signatures and docstrings. Share it only with people who already have access to those
> repositories. It does **not** contain tokens, passwords or full source files.

## 2. Import (the teammate)

**Before you start**

- Install the CLI (`./install.sh`, see the [README](../README.md#install-macos--linux)).
- Create an **empty folder** for the workspace and `cd` into it.

**Run**

```bash
org-code-graph import acme-graph.tgz
```

Output:

```
imported 11 repos, 27 branches, 24986 symbols into /home/you/acme/.org-code-graph/graph
exported 2026-12-03T19:53:26+00:00 · last sync 2026-12-03T19:53:09+00:00
wrote org-code-graph.yaml with the exporter's sources (tokens are not included)
Next: export your token (GITHUB_TOKEN / GITLAB_TOKEN) and run org-code-graph sync — only changes since the export are processed.
```

What `import` did:

1. Checked that the file is a real org-code-graph export and that it is safe to unpack.
2. Installed the database at `.org-code-graph/graph` (or the path in your config / `--db`).
3. Because the folder had no `org-code-graph.yaml`, **created one with the exporter's sources and embedding model**,
   so `sync` knows which orgs/repos to follow. (If you already have a config, it is left untouched.)
4. Opened the imported database to confirm it has the expected content.

**Catch up**

```bash
export GITHUB_TOKEN=ghp_...     # or GITLAB_TOKEN; the variable name is in org-code-graph.yaml (token_env)
org-code-graph sync
```

The first `sync` clones the repositories (plain `git` download) and compares each branch with the export: branches
that did not move are skipped and only new or changed files are parsed. From then on it is a normal workspace.

**Check**

```bash
org-code-graph status     # same counts as the export, plus anything synced since
org-code-graph doctor     # git, ctags, config, token, database
```

Agents can use it right away: `org-code-graph serve` (see [MCP server](../README.md#mcp-server-for-coding-agents)).

---

## What is in the archive

| Included | Not included (re-created automatically) |
|---|---|
| The graph database: repos, branches, files (by content hash), symbols, embeddings, languages, topics | Git mirrors of the repositories (`.org-code-graph/repos`): cloned on the first `sync` |
| `manifest.json`: export date, org-code-graph and relate-db versions, embedding model, counts, list of repos, your configured `sources` | The embedding model (~64 MB): downloaded once on first use |
| | Tokens or any credential |

You can inspect the manifest without importing: `tar -xzOf acme-graph.tgz manifest.json`.

---

## Command reference

```
org-code-graph export ARCHIVE [-c CONFIG] [--db PATH]
org-code-graph import ARCHIVE [-c CONFIG] [--db PATH] [--force] [--write-config | --no-write-config]
```

| Option | Meaning |
|---|---|
| `ARCHIVE` | the `.tgz` to write (export) or read (import) |
| `-c, --config` | config file to use (default `./org-code-graph.yaml`) |
| `--db` | database path, overriding the config |
| `--force` (import) | replace an existing database; the previous one is kept next to it as `graph.bak-YYYYMMDD-HHMMSS`. With `--write-config` it also overwrites an existing config |
| `--write-config` / `--no-write-config` (import) | create `org-code-graph.yaml` from the exporter's sources. Default: only when the folder has none |

---

## Keeping in sync later

- **Normal case: keep running `org-code-graph sync`** (or `watch` / `serve --sync-interval 15m`). After the import,
  each workspace updates itself; you do not need new exports.
- **Re-import** only to start over from a teammate's fresher database:
  `org-code-graph import new-graph.tgz --force` (your current database is kept as a backup).

---

## Troubleshooting

| Message | Why | What to do |
|---|---|---|
| `the database is in use by another process (stop watch/serve first)` | `watch`, `serve` or an agent using the MCP server has the database open | Stop them, export, start them again |
| `no database at … (run org-code-graph sync first)` | Wrong folder or nothing indexed yet | `cd` into the workspace or pass `-c` / `--db` |
| `… already has a database: use --force to replace it` | The target folder already has a database | Import into an empty folder, or add `--force` (the old one is kept as a backup) |
| `org-code-graph.yaml exists: use --force to overwrite it` | You asked for `--write-config` and a config already exists | Drop `--write-config` to keep yours, or add `--force` |
| `warning: the export was embedded with X but your config uses Y` | Your `embeddings` setting differs from the exporter's: searches would compare incompatible vectors | Set `embeddings.backend` / `embeddings.model` in `org-code-graph.yaml` to the values in the warning |
| `warning: exported with relate-db A, you have B` (or org-code-graph) | Different versions on each side | Usually fine; if `status` or `sync` fails, update both sides to the same version (`./install.sh`) |
| `warning: the index was built with parser version N (current: M) … run org-code-graph sync --reindex` | The export was indexed by an older org-code-graph whose parser stored some stale symbols | Run `org-code-graph sync --reindex` once (re-parses every file, about as long as a first sync) |
| `get_symbol_source` / `show`: `no local mirror holds this file … run org-code-graph sync` | The import brings the graph, not the git mirrors the source is read from | Run `org-code-graph sync` once |
| `… is not an org-code-graph export` / `unsupported export format` | The file is not an export, is truncated, or comes from an incompatible version | Ask for the file again; check it was fully downloaded |
| `unsafe path in archive` / `unsupported entry in archive` | The archive was modified or built by hand | Do not use it; ask for a fresh export |
| `this export is a single-file .rl store: point --db to a path ending in .rl` | The exporter uses a single-file `.rl` database | Import with `--db .org-code-graph/graph.rl` |
| `sync` reports `401` / `404` errors for some repos | Missing or insufficient token for private repos | Export the token named in `token_env` with read access to those repos |

# Toy Relate store (for inspection only)

> **The store that matters is the release asset**
> [`corpus-v3/org-code-graph-corpus.tgz`](https://github.com/AranduLabs/org-code-graph/releases/tag/corpus-v3)
> (536 MB, too large for git): the real corpus of 31 repositories on GitHub + GitLab, 109 branches and
> ~103k symbols, exported by `org-code-graph export` and installed by `org-code-graph import` (README →
> [Try it, option B](../../README.md#try-it-judges-start-here)). Use that one to see the use case.

This folder is a tiny **Relate directory store** (~150 KB) built from the toy org that `scripts/make_demo.py`
generates: 3 repos, 6 branches, 16 symbols. It's committed so you can open a real store straight from the
clone, with no download and no sync.

```bash
cd examples/demo-graph
org-code-graph status -c demo.yaml                                 # 3 repos, 6 branches, index version 5
org-code-graph overlap "retry a payment that failed" -c demo.yaml  # Alice's unmerged retry_failed_charge
org-code-graph viz wip -c demo.yaml                                # all work in progress, in the browser
```

The first query downloads the embedding model once (~130 MB, into `.org-code-graph/`, git-ignored).

**Layout** (what Relate writes to disk; every file is needed, including the `.relate.lock` / `.relate.writer`
role markers):

```
graph/
├── .relate/schema/schema.cypher   # constraints, range indexes and the 384-dim vector index
├── manifest.json                  # Relate's store manifest
├── nodes/*.parquet                # Organization, Repository, Branch, FileBlob, Symbol, …
├── relationships/*.parquet        # OWNS, HAS_BRANCH, CONTAINS_FILE, DEFINES, …
└── wal/                           # write-ahead log
```

Read commands (`status`, `search`, `overlap`, `duplicates`, `viz`, `serve`) work as is. `sync` needs the toy git
repos, which aren't committed: run `python3 scripts/make_demo.py demo && cd demo && org-code-graph sync` to rebuild
the same graph from scratch instead.

# Demo video script — org-code-graph (hard limit 2:00, target 1:55)

Rules (Section 4): video **≤ 2 minutes**, your own footage and editing, viewable without login (YouTube /
Vimeo unlisted is fine). Use the Relate name only to identify the product; don't modify the logo or mascot,
and don't suggest Neo4j endorses the project.

Corpus on screen: **github.com/Heliora-Labss** (public, fictional org; the full corpus adds GitLab vireo-health1: 31 repos, 108 branches, 102,716 symbols),
indexed beforehand. Every command and number below was run on 2026-12-08 against that index.
Don't sync live: the first sync takes ≈ 19 min.

Prep:

```bash
mkdir heliora && cd heliora
printf 'database: {path: .org-code-graph/graph}\ncache_dir: .org-code-graph\nsources:\n  - {provider: github, org: Heliora-Labss}\n' > org-code-graph.yaml
org-code-graph sync            # before recording
claude mcp add org-code-graph -- org-code-graph serve -c $PWD/org-code-graph.yaml
```

Terminal: large font, ~100 columns. Browser tab ready for `viz`. Record each scene as its own clip.

---

### 0:00–0:15 · Problem

On screen: Heliora-Labss org page → branch dropdown of one repo.

> "In an org with dozens of repos, the code that matters isn't on `main`. It's on unmerged branches, in
> repos you never cloned. So two engineers build the same thing, and your AI agent, which sees only one
> repo, writes a third copy."

### 0:15–0:35 · What it is, and why a graph

```bash
org-code-graph viz org
```

Show the graph (drag a node). Then flash the schema line from the README.

> "org-code-graph mirrors every repo and **every branch** of a GitHub or GitLab org into one local Relate
> graph. Branches point to content-addressed files, files define symbols, and symbols expose and call HTTP
> endpoints across repos. Relate keeps the graph, vectors and full-text in one embedded store, so a single
> query mixes semantic search with graph traversal."

### 0:35–0:55 · Is someone already building this?

```bash
org-code-graph overlap "score device health against a threshold"
```

Crop to:

```
0.913  DeviceHealthScoringPolicy.applies · Heliora-Labss/control-api
       branch feature/fleet-alerts  new · Marta Iglesias · 2026-12-04
0.913  DeviceHealthScoringPolicy.applies · Heliora-Labss/device-simulator
       branch feature/fleet-scenarios  new · Lucas Bergmann · 2026-12-05
```

> "Two people, two repos, two unmerged branches, the same feature. grep and code search only see `main`,
> so they can't find it. This takes two seconds and shows who and when."

### 0:55–1:15 · Review and consolidate

```bash
org-code-graph review --repo Heliora-Labss/control-api --branch feature/fleet-alerts
org-code-graph duplicates --cross-repo
```

Crop to the `overlap … ~ 1.000 … Lucas Bergmann` block, then to `#1 exact copy 30 copies … load_settings()`.

> "The review works per symbol, not per line. It flags Marta's new class as an identical copy of Lucas's
> work, plus callers outside the diff and endpoint consumers in other repos. And across both orgs, GitHub and GitLab, one config
> loader is copied into 30 repos."

### 1:15–1:40 · The agent (Claude Code over MCP)

Prompt, inside `control-api`:

> *"Add a policy that decides whether device health scoring applies to a telemetry record."*

Show the tool calls (`check_branch_overlap` → `find_similar_implementations` → `get_symbol_source`) and the
answer pointing to Lucas's and Marta's branches. Speed up the waiting 2×, and say so with an on-screen label.

> "The agent checks the org before writing code, and reads one function, not whole files."

### 1:40–1:55 · Proof + close

Slide:

| Claude Code, same 10 tasks, with vs without org-code-graph (measured) | |
|---|---|
| tokens | **−52%** |
| time per task | **~2× faster** (20 s vs 38 s) |
| correct answers | 20/20 in both |
| finding in-flight work on other branches (vs grep/ctags) | only tool that can |

> "Measured with real Claude Code runs: same answers, half the tokens, twice as fast. We also
> benchmarked against two real competitors: we win on intent queries and we're the only one that
> sees branches at all; on plain by-name lookups graphify beats us — for now. This is two devs,
> one week of evenings. With a couple of months to really learn Relate, we'll take that row too.
> org-code-graph: a map and a compass for an ocean of code."

---

### Tips

- Total speech is ≈ 255 words — about 1:55 at a normal pace; rehearse once with a timer and cut "One install
  command, no API keys, reproducible on a public org" from the close if you run long.
- Skip `endpoints` on Heliora: its routes come mostly from vendored Flask tests and look noisy.
- Don't show the BENCH-2/3 absolute numbers (P 0.26, coverage 15%); the video should only claim what
  they support.

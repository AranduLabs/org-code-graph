"""org-code-graph developer CLI."""

from __future__ import annotations

import json
import logging
import sys
import time
from dataclasses import replace
from pathlib import Path
from typing import Optional

import typer
from rich.console import Console
from rich.table import Table

from org_code_graph.app import App, open_app
from org_code_graph.config import DEFAULT_CONFIG_FILE, EXAMPLE_CONFIG, Config, SourceConfig, load_config, parse_interval
from org_code_graph.db import queries
from org_code_graph.sync.engine import SyncReport
from org_code_graph.sync.indexer import INDEX_VERSION
from org_code_graph.sync.scheduler import PeriodicSync

app = typer.Typer(help="org-code-graph — multi-repo, multi-branch code intelligence on Relate.",
                  no_args_is_help=True, add_completion=False)
console = Console()
err = Console(stderr=True)

ConfigOpt = typer.Option(None, "--config", "-c", help="Path to org-code-graph.yaml")
DbOpt = typer.Option(None, "--db", help="Database path (overrides config)")


def _cfg(config: Optional[Path], db: Optional[str] = None) -> Config:
    try:
        cfg = load_config(config)
    except FileNotFoundError as e:
        err.print(f"[red]{e}[/red]")
        raise typer.Exit(2)
    if db:
        cfg = replace(cfg, db_path=db)
    return cfg


def _open(cfg: Config, read_only: bool = False) -> App:
    try:
        a = open_app(cfg, read_only=read_only)
    except Exception as e:  # noqa: BLE001
        err.print(f"[red]cannot open database {cfg.db_path}: {e}[/red]")
        raise typer.Exit(1)
    for w in a.warnings:
        err.print(f"[yellow]warning:[/yellow] {w}")
    if a.read_only and not read_only:
        err.print("[dim]database is locked by another process — using a read-only snapshot[/dim]")
    return a


def _print_report(report: SyncReport) -> None:
    table = Table(title="Sync summary", show_header=False)
    for label, value in [
        ("repos checked", report.repos_checked), ("branches updated", report.branches_updated),
        ("branches unchanged", report.branches_unchanged), ("branches pruned", report.branches_pruned),
        ("blobs re-indexed" if report.reindex else "new blobs indexed", report.blobs_indexed),
        ("symbols written" if report.reindex else "new symbols", report.symbols_indexed),
        ("orphan blobs pruned", report.orphan_blobs_pruned),
        ("orphan symbols pruned", report.orphan_symbols_pruned), ("duration", f"{report.duration_s}s"),
    ]:
        table.add_row(label, str(value))
    console.print(table)
    for e in report.errors:
        err.print(f"[red]error:[/red] {e}")


@app.command()
def init(path: Path = typer.Option(Path(DEFAULT_CONFIG_FILE), "--path", help="Where to write the config"),
         force: bool = typer.Option(False, "--force", help="Overwrite an existing file")) -> None:
    """Scaffold a org-code-graph.yaml."""
    if path.exists() and not force:
        err.print(f"[yellow]{path} already exists (use --force to overwrite)[/yellow]")
        raise typer.Exit(1)
    path.write_text(EXAMPLE_CONFIG)
    console.print(f"[green]wrote {path}[/green] — edit `sources`, export GITHUB_TOKEN / GITLAB_TOKEN, "
                  "then run `org-code-graph sync`.")


@app.command()
def sync(config: Optional[Path] = ConfigOpt, db: Optional[str] = DbOpt,
         provider: Optional[str] = typer.Option(None, help="github | gitlab | local (ad-hoc source)"),
         org: Optional[str] = typer.Option(None, help="GitHub org / GitLab group"),
         user: Optional[str] = typer.Option(None, help="GitHub/GitLab user"),
         repo: list[str] = typer.Option([], "--repo", help="owner/name, URL or local path (repeatable)"),
         only: Optional[str] = typer.Option(None, help="Only sync this repo (name or full name)"),
         reindex: bool = typer.Option(False, "--reindex",
                                      help="Re-parse and re-embed every blob with the current parser, even if "
                                           "no commit changed (needed after upgrades that change indexing)"),
         as_json: bool = typer.Option(False, "--json")) -> None:
    """One-shot incremental sync (`--reindex` rebuilds every symbol)."""
    cfg = _cfg(config, db)
    sources = None
    if provider:
        sources = [SourceConfig(provider=provider, org=org, user=user, repos=list(repo))]
    elif not cfg.sources:
        err.print("[red]no sources configured: run `org-code-graph init` or pass --provider/--org/--repo[/red]")
        raise typer.Exit(2)
    with _open(cfg) as a:
        if a.engine is None:
            err.print("[red]database is locked by another process (watch/serve?); stop it or use trigger_sync[/red]")
            raise typer.Exit(1)

        def on_event(kind: str, data: dict) -> None:
            if not as_json:
                if kind == "repo_start":
                    console.print(f"[bold]→ {data['repo']}[/bold]")
                elif kind == "branch_updated":
                    console.print(f"   [green]✓[/green] {data['branch']}: +{data['blobs']} blobs, "
                                  f"+{data['symbols']} symbols")
                elif kind == "branch_pruned":
                    console.print(f"   [red]✗[/red] {data['branch']} (deleted on remote)")
                elif kind == "repo_error":
                    console.print(f"   [red]error: {data['error']}[/red]")

        a.engine.on_event = on_event
        with console.status("syncing…") if not as_json else _nullctx():
            report = a.sync(only=only, sources=sources, reindex=reindex)
        if reindex and (only or sources) and not as_json:
            err.print("[yellow]partial --reindex (--only/--provider): run a full `sync --reindex` to clear the "
                      "index-version warning[/yellow]")
    if as_json:
        print(json.dumps(report.as_dict(), default=str))
    else:
        _print_report(report)
    if report.errors and not report.repos_checked - len(report.errors):
        raise typer.Exit(1)


class _nullctx:
    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


@app.command()
def watch(config: Optional[Path] = ConfigOpt, db: Optional[str] = DbOpt,
          interval: Optional[str] = typer.Option(None, help="e.g. 30s, 15m, 1h (default from config)")) -> None:
    """Continuous periodic incremental sync."""
    cfg = _cfg(config, db)
    minutes = parse_interval(interval) or cfg.sync_interval_minutes
    with _open(cfg) as a:
        if a.engine is None:
            err.print("[red]database is locked by another process[/red]")
            raise typer.Exit(1)

        def on_result(r: SyncReport) -> None:
            ts = time.strftime("%H:%M:%S")
            changes = [f"{d['repo']}: ~{','.join(d['updated'])}" for d in r.details if d.get("updated")]
            changes += [f"{d['repo']}: -{','.join(d['pruned'])}" for d in r.details if d.get("pruned")]
            console.print(f"[dim]{ts}[/dim] {r.repos_checked} repos · {r.branches_updated} updated · "
                          f"{r.branches_pruned} pruned · {r.blobs_indexed} blobs · {r.duration_s}s"
                          + ("" if not changes else "\n   " + "\n   ".join(changes)))
            for e in r.errors:
                err.print(f"   [red]{e}[/red]")

        sched = PeriodicSync(lambda: a.sync(), interval_s=minutes * 60, on_result=on_result,
                             on_error=lambda e: err.print(f"[red]sync failed: {e}[/red]")).start()
        console.print(f"watching every {minutes:g} min — Ctrl+C to stop")
        try:
            while sched.running:
                time.sleep(0.5)
        except KeyboardInterrupt:
            pass
        finally:
            sched.stop()


def _render_hits(hits: list[dict], overlap: bool = False) -> None:
    if not hits:
        console.print("[yellow]no matches[/yellow]")
        return
    for h in hits:
        console.print(f"[bold cyan]{h['score']:.3f}[/bold cyan]  [bold]{h['qualified_name']}[/bold]"
                      f"{h.get('signature') or ''}  [dim]{h['kind']} · {h.get('language') or ''} · {h['repo']}[/dim]")
        if h.get("description"):
            console.print(f"        {h['description'][:160]}")
        locs = h["locations"]
        for loc in locs[:4]:
            tag = "[green]default[/green]" if loc["is_default"] else "[magenta]branch[/magenta]"
            status = f" [yellow]{loc['status']}[/yellow]" if overlap and loc.get("status") else ""
            who = f" · {loc['author']} · {str(loc.get('updated_at') or '')[:10]}" if not loc["is_default"] else ""
            line = loc.get("start_line", h["start_line"])
            console.print(f"        {tag} {loc['branch']}:{loc['path']}:{line}{status}[dim]{who}[/dim]")
        if len(locs) > 4:
            console.print(f"        [dim]… {len(locs) - 4} more branches[/dim]")


@app.command()
def search(query: str, config: Optional[Path] = ConfigOpt, db: Optional[str] = DbOpt,
           repo: Optional[str] = None, language: Optional[str] = None, topic: Optional[str] = None,
           branches: str = typer.Option("all", help="all | main | non-default"),
           top_k: int = typer.Option(10, "--top-k", "-k"), as_json: bool = typer.Option(False, "--json")) -> None:
    """Semantic search for existing implementations."""
    if branches not in {"all", "main", "non-default"}:
        err.print("[red]--branches must be all, main or non-default[/red]")
        raise typer.Exit(2)
    with _open(_cfg(config, db)) as a:
        hits = a.search(query, top_k=top_k, repo=repo, language=language, topic=topic, branches=branches)
    if as_json:
        print(json.dumps(hits, default=str, indent=1))
    else:
        _render_hits(hits)


@app.command()
def overlap(query: str, config: Optional[Path] = ConfigOpt, db: Optional[str] = DbOpt,
            repo: Optional[str] = None, language: Optional[str] = None, topic: Optional[str] = None,
            top_k: int = typer.Option(10, "--top-k", "-k"),
            min_score: float = typer.Option(0.8, help="Relate cosine score (0..1, 0.5 = unrelated)"),
            ignore_branch: list[str] = typer.Option([], "--ignore-branch",
                                                    help="Extra branch glob to skip (repeatable), e.g. 'legacy/*'"),
            all_branches: bool = typer.Option(False, "--all-branches",
                                              help="Also consider long-lived branches (stable, *-maintenance, …)"),
            as_json: bool = typer.Option(False, "--json")) -> None:
    """Is someone already building this on another branch?

    Long-lived branches listed in `overlap.ignore_branches` (stable, *-maintenance, release/*, …) are skipped.
    """
    cfg = _cfg(config, db)
    ignore = [] if all_branches else [*cfg.overlap_ignore_branches, *ignore_branch]
    with _open(cfg) as a:
        hits = a.overlap(query, top_k=top_k, repo=repo, language=language, topic=topic, min_score=min_score,
                         ignore_branches=ignore)
    if as_json:
        print(json.dumps(hits, default=str, indent=1))
        return
    if hits:
        console.print(f"[bold yellow]⚠ possible overlap with work on {len(hits)} symbol(s):[/bold yellow]")
    _render_hits(hits, overlap=True)


@app.command(epilog="Examples: org-code-graph show '<id from search --json>'  ·  "
                    "org-code-graph show --repo pallets/flask --path src/flask/app.py --name Flask.route")
def show(symbol_id: Optional[str] = typer.Argument(None, help="Symbol id (the `id` of search/overlap results)"),
         config: Optional[Path] = ConfigOpt, db: Optional[str] = DbOpt,
         repo: Optional[str] = typer.Option(None, help="Repository (with --path and --name instead of an id)"),
         path: Optional[str] = typer.Option(None, help="File path inside the repository"),
         name: Optional[str] = typer.Option(None, help="Symbol name, qualified (Class.method) or plain"),
         branch: Optional[str] = typer.Option(None, help="Branch for --repo/--path/--name (default branch first)"),
         context: int = typer.Option(0, "--context", "-C", help="Extra lines before and after"),
         max_lines: int = typer.Option(200, help="Cap on printed lines"),
         as_json: bool = typer.Option(False, "--json")) -> None:
    """Print the source of one symbol, read from the local git mirror (no checkout)."""
    from rich.syntax import Syntax

    if not symbol_id and not (repo and path and name):
        err.print("[red]pass a symbol id, or --repo, --path and --name[/red]")
        raise typer.Exit(2)
    with _open(_cfg(config, db)) as a:
        out = a.symbol_source(symbol_id, repo=repo, path=path, name=name, branch=branch, context=context,
                              max_lines=max_lines)
    if as_json:
        print(json.dumps(out, default=str, indent=1))
        if "error" in out:
            raise typer.Exit(1)
        return
    if "error" in out:
        err.print(f"[red]{out['error']}[/red]")
        raise typer.Exit(1)
    console.print(f"[bold]{out['qualified_name']}[/bold]{out.get('signature') or ''}  "
                  f"[dim]{out['kind']} · {out.get('language') or ''}[/dim]")
    console.print(f"[cyan]{out['repo']}[/cyan] {out['path']}:{out['lines']}  "
                  f"[dim]branches: {', '.join(out['branches'])}"
                  + (f" · also in {', '.join(out['also_in'])}" if out.get("also_in") else "") + "[/dim]")
    first = int(out["lines"].split("-")[0])
    console.print(Syntax(out["source"], Syntax.guess_lexer(out["path"], out["source"]), line_numbers=True,
                         start_line=first, word_wrap=False))
    if out.get("truncated"):
        err.print(f"[yellow]{out['truncated']}[/yellow]")


@app.command(epilog="Examples: org-code-graph calls '<id>' --callers --depth 2  ·  "
                    "org-code-graph calls --repo pallets/flask --path src/flask/sansio/scaffold.py --name Scaffold.route")
def calls(symbol_id: Optional[str] = typer.Argument(None, help="Symbol id (the `id` of search/overlap/show results)"),
          config: Optional[Path] = ConfigOpt, db: Optional[str] = DbOpt,
          repo: Optional[str] = typer.Option(None, help="Repository (with --path and --name instead of an id)"),
          path: Optional[str] = typer.Option(None, help="File path inside the repository"),
          name: Optional[str] = typer.Option(None, help="Symbol name, qualified (Class.method) or plain"),
          branch: Optional[str] = typer.Option(None, help="Branch to resolve calls on (default branch)"),
          callers: bool = typer.Option(False, "--callers", help="Who calls it"),
          callees: bool = typer.Option(False, "--callees", help="What it calls (default)"),
          depth: int = typer.Option(1, "--depth", "-d", min=1, max=3, help="Hops (1-3)"),
          max_nodes: int = typer.Option(60, help="Cap on expanded nodes"),
          as_json: bool = typer.Option(False, "--json")) -> None:
    """Call tree of one symbol: what it calls (--callees, default) and/or who calls it (--callers)."""
    from org_code_graph.mcp.render import render_calls

    if not symbol_id and not (repo and path and name):
        err.print("[red]pass a symbol id, or --repo, --path and --name[/red]")
        raise typer.Exit(2)
    direction = "both" if callers and callees else "callers" if callers else "callees"
    with _open(_cfg(config, db)) as a:
        out = a.trace_calls(symbol_id, repo=repo, path=path, name=name, branch=branch, direction=direction,
                            depth=depth, max_nodes=max_nodes)
    if as_json:
        print(json.dumps(out, default=str, indent=1))
    elif "error" in out:
        err.print(f"[red]{out['error']}[/red]")
    else:
        print(render_calls(out))
    if "error" in out:
        raise typer.Exit(1)


@app.command(epilog="Examples: org-code-graph review --path .  (your working tree, uncommitted work included)  ·  "
                    "org-code-graph review --repo acme/api --branch feat/x  ·  pre-commit: "
                    "org-code-graph review --path . --fail-on removed-called")
def review(config: Optional[Path] = ConfigOpt, db: Optional[str] = DbOpt,
           path: Optional[str] = typer.Option(None, "--path", "-p", help="Local git working tree to review"),
           repo: Optional[str] = typer.Option(None, help="Indexed repository (with --branch, or to pin --path)"),
           branch: Optional[str] = typer.Option(None, help="Indexed branch to review (with --repo)"),
           base: Optional[str] = typer.Option(None, help="Base ref (default: the repo's default branch)"),
           duplicate_min_score: float = typer.Option(0.92, help="Score above which added code counts as a duplicate"),
           overlap_min_score: float = typer.Option(0.92, help="Score above which other branches' work overlaps"),
           no_tests: bool = typer.Option(False, "--no-tests", help="Ignore test files"),
           max_symbols: int = typer.Option(200, help="Cap on listed symbols"),
           fail_on: list[str] = typer.Option([], "--fail-on", help="Exit 1 when found (repeatable): "
                                             "removed-called, signature-called, duplicate, overlap, "
                                             "endpoint-consumed, unmatched-call"),
           as_json: bool = typer.Option(False, "--json")) -> None:
    """Review a change by symbol: what changed, who it breaks, what it duplicates, which endpoints it touches."""
    from org_code_graph.mcp.render import render

    if not path and not (repo and branch):
        err.print("[red]pass --path (a working tree) or --repo and --branch[/red]")
        raise typer.Exit(2)
    with _open(_cfg(config, db)) as a:
        out = a.review_changes(repo=repo, branch=branch, path=path, base=base,
                               duplicate_min_score=duplicate_min_score, overlap_min_score=overlap_min_score,
                               include_tests=not no_tests, max_symbols=max_symbols)
    if as_json:
        print(json.dumps(out, default=str, indent=1))
    else:
        print(render("review_changes", out))
    if "error" in out:
        raise typer.Exit(1)
    failed = _review_failures(out, fail_on)
    if failed:
        err.print(f"[red]review failed: {', '.join(failed)}[/red]")
        raise typer.Exit(1)


def _review_failures(out: dict, fail_on: list[str]) -> list[str]:
    checks = {
        "removed-called": any(i["risk"] == "removed but still called" for i in out.get("impact") or []),
        "signature-called": any(i["risk"].startswith("signature changed") for i in out.get("impact") or []),
        "duplicate": bool(out.get("duplicates")),
        "overlap": bool(out.get("overlap")),
        "endpoint-consumed": any(e.get("risk") == "endpoint removed but still consumed"
                                 for e in (out.get("contracts") or {}).get("exposed") or []),
        "unmatched-call": bool((out.get("contracts") or {}).get("consumed_unmatched")),
    }
    unknown = [f for f in fail_on if f not in checks]
    if unknown:
        err.print(f"[red]unknown --fail-on value(s): {', '.join(unknown)}[/red]")
        raise typer.Exit(2)
    return [f for f in fail_on if checks[f]]


@app.command(epilog="Examples: org-code-graph duplicates --cross-repo  ·  org-code-graph duplicates --repo acme/api "
                    "--min-score 0.9 --min-lines 10")
def duplicates(config: Optional[Path] = ConfigOpt, db: Optional[str] = DbOpt,
               repo: Optional[str] = typer.Option(None, help="Only clusters with a member in this repository"),
               min_score: float = typer.Option(0.93, help="Similarity threshold (Relate cosine, 0.5 = unrelated)"),
               min_lines: int = typer.Option(6, help="Ignore shorter functions"),
               kind: list[str] = typer.Option([], "--kind", help="Symbol kinds (repeatable; default function, method)"),
               cross_repo: bool = typer.Option(False, "--cross-repo", help="Only clusters spanning repositories"),
               include_tests: bool = typer.Option(False, "--include-tests"),
               limit: int = typer.Option(20, "--limit", "-n"),
               as_json: bool = typer.Option(False, "--json")) -> None:
    """Consolidation candidates: copies, clones and look-alike functions across the default branches."""
    from org_code_graph.mcp.render import render

    with _open(_cfg(config, db)) as a:
        out = a.consolidation_candidates(repo=repo, min_score=min_score, min_lines=min_lines, kinds=kind or None,
                                         cross_repo_only=cross_repo, include_tests=include_tests, limit=limit)
    print(json.dumps(out, default=str, indent=1) if as_json else render("find_consolidation_candidates", out))


@app.command(epilog="Examples: org-code-graph endpoints '/api/courses/{id}'  ·  org-code-graph endpoints --repo "
                    "acme/web --unmatched")
def endpoints(query: Optional[str] = typer.Argument(None, help="Path or fragment, e.g. /api/courses/{id} or courses"),
              config: Optional[Path] = ConfigOpt, db: Optional[str] = DbOpt,
              method: Optional[str] = typer.Option(None, help="HTTP method"),
              repo: Optional[str] = typer.Option(None, help="Exposed or consumed by this repository"),
              all_branches: bool = typer.Option(False, "--all-branches", help="Include feature branches"),
              unmatched: bool = typer.Option(False, "--unmatched", help="Client calls no indexed service exposes"),
              limit: int = typer.Option(50, "--limit", "-n"),
              as_json: bool = typer.Option(False, "--json")) -> None:
    """HTTP endpoints: who exposes each route and who calls it, across repositories."""
    from org_code_graph.mcp.render import render

    with _open(_cfg(config, db)) as a:
        out = a.endpoints(query, method=method, repo=repo, all_branches=all_branches, unmatched=unmatched,
                          limit=limit)
    print(json.dumps(out, default=str, indent=1) if as_json else render("trace_endpoint", out))


@app.command()
def repos(config: Optional[Path] = ConfigOpt, db: Optional[str] = DbOpt, language: Optional[str] = None,
          topic: Optional[str] = None, as_json: bool = typer.Option(False, "--json")) -> None:
    """List indexed repositories."""
    with _open(_cfg(config, db)) as a:
        rows = queries.discover_repos(a.db, language=language, topic=topic)
    if as_json:
        print(json.dumps(rows, default=str, indent=1))
        return
    table = Table("repository", "branches", "languages", "topics")
    for r in rows:
        langs = ", ".join(f"{l['name']} {l['percentage']:.0f}%" for l in r["languages"][:3])
        table.add_row(r["full_name"], str(r["branches"]), langs, ", ".join(r["topics"][:6]))
    console.print(table)


@app.command()
def status(config: Optional[Path] = ConfigOpt, db: Optional[str] = DbOpt,
           as_json: bool = typer.Option(False, "--json")) -> None:
    """Database statistics."""
    cfg = _cfg(config, db)
    with _open(cfg) as a:
        st = queries.stats(a.db)
        st["index_version"] = a.index_version
        st["index_version_current"] = INDEX_VERSION
    if as_json:
        print(json.dumps(st, default=str))
        return
    table = Table(title=f"org-code-graph · {cfg.db_path}", show_header=False)
    for label, key in [("organizations", "Organization"), ("repositories", "Repository"), ("branches", "Branch"),
                       ("file blobs", "FileBlob"), ("symbols", "Symbol"), ("languages", "ProgrammingLanguage"),
                       ("topics", "Topic"), ("last sync", "last_synced_at")]:
        table.add_row(label, str(st.get(key) if st.get(key) is not None else "—"))
    outdated = st["index_version"] < INDEX_VERSION
    table.add_row("index version", f"{st['index_version']}" + (f" [yellow](outdated, current {INDEX_VERSION}: run "
                                                               "`org-code-graph sync --reindex`)[/yellow]"
                                                               if outdated else ""))
    console.print(table)


@app.command()
def viz(view: str = typer.Argument("org", help="Preset view (see --list)"),
        config: Optional[Path] = ConfigOpt, db: Optional[str] = DbOpt,
        query: Optional[str] = typer.Option(None, "--query", "-q", help="Custom read-only Cypher returning nodes/rels"),
        text: Optional[str] = typer.Option(None, "--text", "-t", help="Search text for the `search` view"),
        repo: Optional[str] = typer.Option(None, help="Restrict to one repository"),
        branch: Optional[str] = typer.Option(None, help="Branch for the `repo` view"),
        limit: int = typer.Option(500, help="Max rows of the underlying query"),
        top_k: int = typer.Option(8, "--top-k", "-k", help="Hits for the `search` view"),
        min_score: float = typer.Option(0.8, help="Minimum score for the `search` view"),
        out: Optional[Path] = typer.Option(None, "--out", "-o", help="HTML output file"),
        open_browser: bool = typer.Option(True, "--open/--no-open", help="Open the page in the browser"),
        list_views: bool = typer.Option(False, "--list", help="List preset views")) -> None:
    """Interactive graph view (standalone HTML)."""
    from org_code_graph.app import assert_read_only_cypher
    from org_code_graph.viz import PRESETS, write_view

    if list_views:
        table = Table("view", "shows")
        for p in PRESETS.values():
            table.add_row(p.name, p.description + (" [needs --repo]" if p.needs_repo else ""))
        console.print(table)
        return
    if query is None and view not in PRESETS:
        err.print(f"[red]unknown view {view!r}; available: {', '.join(PRESETS)}[/red]")
        raise typer.Exit(2)
    if query is None and PRESETS[view].needs_repo and not repo:
        err.print(f"[red]the `{view}` view needs --repo[/red]")
        raise typer.Exit(2)
    if query is None and view == "search" and not text:
        err.print("[red]the `search` view needs --text \"what you are looking for\"[/red]")
        raise typer.Exit(2)
    if query is not None:
        try:
            assert_read_only_cypher(query)
        except ValueError as e:
            err.print(f"[red]{e}[/red]")
            raise typer.Exit(2)
    cfg = _cfg(config, db)
    from org_code_graph.db.queries import branch_globs_to_regex

    params: dict = {"repo": repo, "branch": branch, "limit": limit,
                    "ignore": branch_globs_to_regex(cfg.overlap_ignore_branches)}
    with _open(cfg) as a:
        if view == "search" and query is None:
            params["ids"] = [h["id"] for h in a.search(text, top_k=top_k, repo=repo) if h["score"] >= min_score]
        target = out or Path(cfg.cache_dir) / "viz" / f"{'custom' if query else view}.html"
        try:
            path, vg = write_view(a.db, target, preset=None if query else view, cypher=query, params=params)
        except ValueError as e:
            err.print(f"[yellow]{e}[/yellow]")
            raise typer.Exit(1)
    console.print(f"[green]wrote {path}[/green] ({len(vg.nodes)} nodes, {len(vg.relationships)} relationships)")
    if query is None and getattr(vg, "row_count", 0) >= limit:
        err.print(f"[yellow]warning:[/yellow] the view hit --limit {limit} and is incomplete: "
                  "narrow it with --repo or raise --limit")
    if open_browser:
        import webbrowser

        webbrowser.open(path.resolve().as_uri())


@app.command()
def doctor(config: Optional[Path] = ConfigOpt,
           download_model: bool = typer.Option(False, "--download-model",
                                               help="Download/verify the embedding model now"),
           download_grammars: bool = typer.Option(False, "--download-grammars",
                                                  help="Download the tree-sitter grammars used for call "
                                                       "extraction now (otherwise fetched on first use)")) -> None:
    """Check the installation (git, Universal Ctags, tree-sitter grammars, config, database, embedding model)."""
    import platform
    import shutil
    import subprocess

    from org_code_graph.parsing.ctags import CtagsNotFound, find_ctags

    ok = True
    table = Table("check", "status", "detail")

    def row(name: str, good: bool, detail: str, required: bool = True) -> None:
        nonlocal ok
        ok = ok and (good or not required)
        mark = "[green]ok[/green]" if good else ("[red]missing[/red]" if required else "[yellow]warn[/yellow]")
        table.add_row(name, mark, detail)

    row("python", sys.version_info >= (3, 11), f"{platform.python_version()} ({sys.executable})")
    git_bin = shutil.which("git")
    row("git", bool(git_bin), subprocess.run(["git", "--version"], capture_output=True, text=True).stdout.strip()
        if git_bin else "install git")
    cfg = _cfg(config)
    try:
        ctags = find_ctags(cfg.ctags_path)
        row("universal-ctags", True, ctags)
    except CtagsNotFound as e:
        row("universal-ctags", False, str(e))
    from org_code_graph.parsing.calls import GRAMMARS, available_grammars, download_grammars

    if download_grammars:
        with console.status("downloading tree-sitter grammars…"):
            download_grammars()
    cached = available_grammars()
    missing = [g for g in GRAMMARS if g not in cached]
    row("tree-sitter grammars", not missing, f"{len(cached)}/{len(GRAMMARS)} cached" +
        (f"; missing {', '.join(missing)} (fetched on first use; `doctor --download-grammars`)" if missing else ""),
        required=False)
    row("config", cfg.path is not None, str(cfg.path) if cfg.path else "no org-code-graph.yaml here "
        "(run `org-code-graph init`)", required=False)
    row("sources", bool(cfg.sources), f"{len(cfg.sources)} configured", required=False)
    for src in cfg.sources:
        if src.provider in {"github", "gitlab"}:
            row(f"token {src.provider}", bool(src.token), src.token_env or f"{src.provider.upper()}_TOKEN",
                required=False)
    try:
        from org_code_graph.db.client import open_db

        if cfg.db_path != ":memory:" and not Path(cfg.db_path).exists():
            raise FileNotFoundError("not created yet (run `org-code-graph sync`)")
        with open_db(cfg.db_path, fallback_read_only=True) as g:
            n = g.query("MATCH (s:Symbol) RETURN count(s) AS n")[0]["n"]
            version = queries.get_index_version(g) or INDEX_VERSION
        row("database", True, f"{cfg.db_path} ({n} symbols{', read-only snapshot' if g.read_only else ''})")
        row("index version", version >= INDEX_VERSION,
            f"{version}" if version >= INDEX_VERSION else
            f"{version} < {INDEX_VERSION}: stale symbols, run `org-code-graph sync --reindex`", required=False)
    except Exception as e:  # noqa: BLE001
        row("database", False, f"{cfg.db_path}: {e}", required=not isinstance(e, FileNotFoundError))
    try:
        import neo4j_viz  # noqa: F401

        row("neo4j-viz", True, "graph views available", required=False)
    except ImportError:
        row("neo4j-viz", False, "pip install neo4j-viz (for `viz`)", required=False)
    if download_model and cfg.embedding_backend != "hash":
        from org_code_graph.app import make_embedder

        try:
            with console.status(f"loading {cfg.embedding_model}…"):
                dim = len(make_embedder(cfg).embed(["hello"])[0])
            row("embedding model", True, f"{cfg.embedding_model} ({dim} dims)")
        except Exception as e:  # noqa: BLE001
            row("embedding model", False, str(e))
    console.print(table)
    if not ok:
        raise typer.Exit(1)


def _human_bytes(n: int) -> str:
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024 or unit == "GB":
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024
    return f"{n} B"


@app.command("export", epilog="Example: org-code-graph export acme-graph.tgz\n\n"
                               "Stop `watch`/`serve` first. Full guide: docs/SHARING.md")
def export_cmd(archive: Path = typer.Argument(..., help="Output file, e.g. pallets-graph.tgz"),
               config: Optional[Path] = ConfigOpt, db: Optional[str] = DbOpt) -> None:
    """Package the indexed database into one file so a teammate can import it instead of re-indexing.

    The archive holds the graph and a manifest (versions, embedding model, sources). It never contains tokens.
    """
    from org_code_graph.portable import PortableError, export_store

    cfg = _cfg(config, db)
    try:
        with console.status("exporting…"):
            m = export_store(cfg, archive)
    except PortableError as e:
        err.print(f"[red]{e}[/red]")
        raise typer.Exit(1)
    st = m["stats"]
    console.print(f"[green]wrote {archive}[/green] ({_human_bytes(m['archive_bytes'])}): {st['Repository']} repos, "
                  f"{st['Branch']} branches, {st['Symbol']} symbols · model {(m['embedding'] or {}).get('model')}")
    console.print("Your teammate runs: [bold]org-code-graph import "
                  f"{archive.name}[/bold] then [bold]org-code-graph sync[/bold] (with their own token).")


@app.command("import", epilog="Example (in a new, empty folder): org-code-graph import acme-graph.tgz && "
                               "export GITHUB_TOKEN=... && org-code-graph sync\n\nFull guide: docs/SHARING.md")
def import_cmd(archive: Path = typer.Argument(..., exists=True, dir_okay=False, help="File created by `export`"),
               config: Optional[Path] = ConfigOpt, db: Optional[str] = DbOpt,
               force: bool = typer.Option(False, "--force", help="Replace an existing database (kept as backup)"),
               write_config: Optional[bool] = typer.Option(
                   None, "--write-config/--no-write-config",
                   help="Create org-code-graph.yaml from the exporter's sources (default: only if missing)")) -> None:
    """Install a database exported by a teammate; then run `sync` to catch up on what changed.

    If the folder has no org-code-graph.yaml, one is created with the exporter's sources and embedding model.
    An existing database is never replaced unless --force (the old one is kept as a backup).
    """
    from org_code_graph.config import DEFAULT_CONFIG_FILE
    from org_code_graph.portable import PortableError, compatibility_warnings, config_from_manifest, import_store, \
        read_manifest

    try:
        manifest = read_manifest(archive)
    except PortableError as e:
        err.print(f"[red]{e}[/red]")
        raise typer.Exit(1)
    cfg_path = config or Path(DEFAULT_CONFIG_FILE)
    wrote_config = False
    if write_config or (write_config is None and not cfg_path.exists()):
        if cfg_path.exists() and not force:
            err.print(f"[red]{cfg_path} exists: use --force to overwrite it[/red]")
            raise typer.Exit(1)
        cfg_path.write_text(config_from_manifest(manifest))
        wrote_config = True
    cfg = _cfg(cfg_path if cfg_path.exists() else None, db)
    try:
        with console.status("importing…"):
            m = import_store(cfg, archive, force=force)
    except PortableError as e:
        err.print(f"[red]{e}[/red]")
        raise typer.Exit(1)
    st = m["stats"]
    console.print(f"[green]imported[/green] {st['Repository']} repos, {st['Branch']} branches, {st['Symbol']} symbols "
                  f"into {cfg.db_path}")
    console.print(f"[dim]exported {m['created_at']} · last sync {st.get('last_synced_at') or '—'}[/dim]")
    if m.get("backup"):
        console.print(f"previous database kept at {m['backup']}")
    if wrote_config:
        console.print(f"wrote {cfg_path} with the exporter's sources (tokens are not included)")
    for w in compatibility_warnings(m, cfg):
        err.print(f"[yellow]warning:[/yellow] {w}")
    console.print("Next: export your token (GITHUB_TOKEN / GITLAB_TOKEN) and run [bold]org-code-graph sync[/bold] — "
                  "only changes since the export are processed.")


@app.command()
def serve(config: Optional[Path] = ConfigOpt, db: Optional[str] = DbOpt,
          sync_interval: Optional[str] = typer.Option(None, "--sync-interval",
                                                      help="Run periodic sync in-process (e.g. 15m)")) -> None:
    """Start the MCP stdio server."""
    from org_code_graph.mcp.server import serve as run_server

    logging.basicConfig(stream=sys.stderr, level=logging.INFO)  # stdout belongs to the MCP protocol
    cfg = _cfg(config, db)
    a = open_app(cfg)
    if a.read_only:
        logging.warning("database locked by another process: serving a read-only snapshot, sync disabled")
    try:
        run_server(a, parse_interval(sync_interval) if sync_interval else None)
    finally:
        a.close()


def main() -> None:  # pragma: no cover
    app()


if __name__ == "__main__":  # pragma: no cover
    main()

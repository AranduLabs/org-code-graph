"""Review a change at the symbol level: a feature branch of an indexed repo, or a local working tree.

A 3,000-line diff is usually a dozen functions. ``review_changes`` turns it into what a reviewer (human or
agent) needs, in a few hundred tokens:

* **symbols**: added / modified (``signature`` changed or body only) / removed / moved, per file;
* **impact**: callers, on the indexed default branch, of every modified or removed symbol, split into the ones
  the diff also touches and the ones it does not (removed but still called = probable break);
* **duplicates**: added code that already exists on a default branch: structural clones (same token shape,
  names and literals abstracted) and semantic look-alikes (vector score);
* **overlap**: added code that resembles work in progress on other branches (with author);
* **contracts**: HTTP endpoints the change exposes, modifies or removes, with the consumers that call them
  from other repositories, and endpoints it calls that no indexed service exposes.

The comparison is always against the merge-base, so changes that landed on the default branch after the
branch was cut are not reported as reverted. Branch mode reads the bare mirror (no checkout); worktree mode runs
git in the given directory and includes staged, unstaged and untracked files.
"""

from __future__ import annotations

import logging
import os
import subprocess
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any

from org_code_graph.db import queries
from org_code_graph.git import mirror
from org_code_graph.sync.indexer import BlobInput, parse_blobs

if TYPE_CHECKING:
    from org_code_graph.app import App

log = logging.getLogger(__name__)

ZERO_SHA = "0" * 40
CALLABLE_KINDS = {"function", "method", "class", "struct", "interface", "trait", "enum", "type"}
DEFAULT_DUPLICATE_SCORE = 0.92
DEFAULT_OVERLAP_SCORE = 0.92
MAX_FILES = 3000
MAX_SIMILARITY_CHECKS = 40
MAX_CALLERS_LISTED = 8
MAX_MATCHES = 3
CHARS_PER_TOKEN = 4
MAX_SHAPE_GROUP = 25


class ReviewError(RuntimeError):
    pass


@dataclass
class FileChange:
    status: str  # A M D R
    old_path: str | None
    new_path: str | None
    old_sha: str | None
    new_sha: str | None
    added: int = 0
    deleted: int = 0

    @property
    def path(self) -> str:
        return self.new_path or self.old_path or ""


@dataclass
class Side:
    """How to read one side of the comparison."""
    read: Callable[[list[str]], dict[str, bytes]]  # blob shas -> contents
    read_paths: Callable[[list[str]], dict[str, bytes]] | None = None  # worktree: path -> content


@dataclass
class Context:
    repo: dict[str, Any] | None
    mode: str
    head_label: str
    head_branch: str | None
    base_label: str
    merge_base: str
    changes: list[FileChange]
    base: Side
    head: Side
    diff_chars: int = 0
    warnings: list[str] = field(default_factory=list)


# -- git plumbing -------------------------------------------------------------------------------------
def _git_wt(path: Path, *args: str, input: bytes | None = None) -> bytes:
    return mirror.git(None, "-C", str(path), *args, input=input)


def parse_raw_diff(raw: bytes, numstat: bytes) -> list[FileChange]:
    """``git diff --raw -z --no-abbrev -M`` + ``git diff --numstat -z -M`` -> FileChanges."""
    changes: list[FileChange] = []
    parts = raw.split(b"\x00")
    i = 0
    while i < len(parts):
        meta = parts[i].decode()
        if not meta.startswith(":"):
            i += 1
            continue
        _, _, old_sha, new_sha, status = meta[1:].split(" ")
        kind = status[0]
        if kind in "RC":
            old, new = parts[i + 1].decode("utf-8", "replace"), parts[i + 2].decode("utf-8", "replace")
            i += 3
        else:
            old = new = parts[i + 1].decode("utf-8", "replace")
            i += 2
        if kind == "C":
            kind, old, old_sha = "A", None, None
        changes.append(FileChange(
            status=kind if kind in "AMDR" else "M",
            old_path=None if kind == "A" else old, new_path=None if kind == "D" else new,
            old_sha=None if kind == "A" or old_sha == ZERO_SHA else old_sha,
            new_sha=None if kind == "D" or new_sha == ZERO_SHA else new_sha))
    stats: dict[str, tuple[int, int]] = {}
    parts = numstat.split(b"\x00")
    i = 0
    while i < len(parts):
        rec = parts[i].decode("utf-8", "replace")
        if not rec:
            i += 1
            continue
        fields = rec.split("\t")
        if len(fields) < 3:
            i += 1
            continue
        a, d, path = fields[0], fields[1], fields[2]
        if path == "" and i + 2 < len(parts):  # rename: path pair follows
            path = parts[i + 2].decode("utf-8", "replace")
            i += 3
        else:
            i += 1
        stats[path] = (int(a) if a.isdigit() else 0, int(d) if d.isdigit() else 0)
    for c in changes:
        c.added, c.deleted = stats.get(c.path, (0, 0))
    return changes


_DIFF_FLAGS = ("--no-ext-diff", "--no-textconv", "--no-color", "-M")


def _indexable(c: FileChange) -> bool:
    """Path filter (size is checked when the content is read)."""
    return mirror.is_indexable(c.path, 1, max_bytes=10**12)


def branch_context(app: App, repo: str, branch: str, base: str | None = None) -> Context:
    info = _find_repo(app, repo)
    if info is None:
        raise ReviewError(f"repository not indexed: {repo}")
    mpath = app.mirror_path(info["provider"] or "local", info["full_name"])
    if not (mpath / "HEAD").exists():
        raise ReviewError(f"no local mirror for {info['full_name']} ({mpath}): run `org-code-graph sync`")
    base = base or info.get("default_branch") or mirror.default_branch(mpath) or "main"
    try:
        head_sha = mirror.git(mpath, "rev-parse", "--verify", f"{branch}^{{commit}}").decode().strip()
        base_sha = mirror.git(mpath, "rev-parse", "--verify", f"{base}^{{commit}}").decode().strip()
        mb = mirror.git(mpath, "merge-base", base_sha, head_sha).decode().strip()
    except mirror.GitError as e:
        raise ReviewError(f"cannot resolve {branch} / {base} in {info['full_name']}: {e}") from e
    raw = mirror.git(mpath, "diff", *_DIFF_FLAGS, "--raw", "-z", "--no-abbrev", mb, head_sha)
    numstat = mirror.git(mpath, "diff", *_DIFF_FLAGS, "--numstat", "-z", mb, head_sha)
    changes = parse_raw_diff(raw, numstat)
    diff_chars = len(mirror.git(mpath, "diff", *_DIFF_FLAGS, mb, head_sha))
    side = Side(read=lambda shas: mirror.read_blobs(mpath, shas))
    return Context(repo=info, mode="branch", head_label=branch, head_branch=branch, base_label=base,
                   merge_base=mb, changes=changes, base=side, head=side, diff_chars=diff_chars)


def worktree_context(app: App, path: str | Path, base: str | None = None, repo: str | None = None) -> Context:
    wt = Path(path).expanduser().resolve()
    try:
        top = Path(_git_wt(wt, "rev-parse", "--show-toplevel").decode().strip())
        git_dir = Path(_git_wt(top, "rev-parse", "--absolute-git-dir").decode().strip())
    except mirror.GitError as e:
        raise ReviewError(f"not a git working tree: {wt}") from e
    warnings: list[str] = []
    info = _find_repo(app, repo) if repo else _match_worktree_repo(app, top, warnings)
    if info is None:
        warnings.append("this working tree is not an indexed repository (pass repo=...): impact on callers "
                        "is not computed; duplicates/overlap/contracts still search the whole index")
    try:
        head_branch = _git_wt(top, "symbolic-ref", "--quiet", "--short", "HEAD").decode().strip()
    except mirror.GitError:
        head_branch = None
    base = base or _default_base(top, info)
    try:
        mb = _git_wt(top, "merge-base", base, "HEAD").decode().strip()
    except mirror.GitError as e:
        raise ReviewError(f"cannot find the merge-base of HEAD and {base!r} in {top}: pass base=...") from e
    raw = _git_wt(top, "diff", *_DIFF_FLAGS, "--raw", "-z", "--no-abbrev", mb)
    numstat = _git_wt(top, "diff", *_DIFF_FLAGS, "--numstat", "-z", mb)
    changes = parse_raw_diff(raw, numstat)
    diff_chars = len(_git_wt(top, "diff", *_DIFF_FLAGS, mb))
    untracked = [p for p in _git_wt(top, "ls-files", "--others", "--exclude-standard", "-z")
                 .decode("utf-8", "replace").split("\x00") if p]
    max_bytes = app.cfg.max_file_kb * 1024
    for p in untracked:
        f = top / p
        try:
            size = f.stat().st_size if f.is_file() else -1
        except OSError:
            continue
        if size < 0:
            continue
        diff_chars += size
        added = 0
        if mirror.is_indexable(p, size, max_bytes):  # only read what could be code
            try:
                data = f.read_bytes()
                added = data.count(b"\n") + (0 if data.endswith(b"\n") or not data else 1)
            except OSError:
                continue
        changes.append(FileChange(status="A", old_path=None, new_path=p, old_sha=None, new_sha=None, added=added))
    # working-tree files: hash them so content that is already indexed is reused from the graph
    pending = [c for c in changes if c.new_path and c.new_sha is None and (top / c.new_path).is_file()]
    if pending:
        out = _git_wt(top, "hash-object", "--stdin-paths", input="\n".join(c.new_path for c in pending).encode())
        for c, sha in zip(pending, out.decode().split()):
            c.new_sha = sha

    def read_paths(paths: list[str]) -> dict[str, bytes]:
        res = {}
        for p in paths:
            try:
                res[p] = (top / p).read_bytes()
            except OSError:
                pass
        return res

    return Context(repo=info, mode="worktree", head_label=f"{top} (working tree, {head_branch or 'detached'})",
                   head_branch=head_branch, base_label=base, merge_base=mb, changes=changes,
                   base=Side(read=lambda shas: mirror.read_blobs(git_dir, shas)),
                   head=Side(read=lambda shas: mirror.read_blobs(git_dir, shas), read_paths=read_paths),
                   diff_chars=diff_chars, warnings=warnings)


def _find_repo(app: App, repo: str | None) -> dict[str, Any] | None:
    if not repo:
        return None
    for r in queries.repositories(app.db):
        if repo in (r["id"], r["full_name"], r["name"]):
            return r
    return None


def _norm_url(url: str) -> str:
    u = url.strip().rstrip("/").removesuffix(".git").lower()
    for pre in ("https://", "http://", "ssh://", "git://"):
        u = u.removeprefix(pre)
    u = u.split("@", 1)[-1].replace(":", "/")
    return u


def _match_worktree_repo(app: App, top: Path, warnings: list[str]) -> dict[str, Any] | None:
    repos = queries.repositories(app.db)
    urls = set()
    try:
        for line in _git_wt(top, "remote", "-v").decode().splitlines():
            parts = line.split()
            if len(parts) >= 2:
                urls.add(_norm_url(parts[1]))
    except mirror.GitError:
        pass
    for r in repos:
        if r.get("url") and (_norm_url(r["url"]) in urls or os.path.realpath(r["url"]) == str(top)):
            return r
        if any(u.endswith("/" + r["full_name"].lower()) for u in urls):
            return r
    same_name = [r for r in repos if r["name"] == top.name]
    if len(same_name) == 1:
        warnings.append(f"matched the working tree to {same_name[0]['full_name']} by directory name only "
                        "(no matching remote URL): pass repo=... if that is wrong")
        return same_name[0]
    return None


def _default_base(top: Path, info: dict[str, Any] | None) -> str:
    cands = []
    if info and info.get("default_branch"):
        cands += [f"origin/{info['default_branch']}", info["default_branch"]]
    try:
        ref = _git_wt(top, "symbolic-ref", "--quiet", "refs/remotes/origin/HEAD").decode().strip()
        cands.append(ref.removeprefix("refs/remotes/"))
    except mirror.GitError:
        pass
    cands += ["origin/main", "main", "origin/master", "master"]
    for c in cands:
        try:
            _git_wt(top, "rev-parse", "--verify", "--quiet", f"{c}^{{commit}}")
            return c
        except mirror.GitError:
            continue
    raise ReviewError(f"cannot guess the base branch of {top}: pass base=...")


# -- symbols of both sides -----------------------------------------------------------------------------
def _load_symbols(app: App, ctx: Context, changes: list[FileChange]) -> tuple[dict, dict]:
    """(base, head) symbols per FileChange index. Indexed blobs come from the graph, others are parsed here without
    embedding them (only the added symbols that get a similarity check are embedded, in ``_vectors``)."""
    max_bytes = app.cfg.max_file_kb * 1024
    shas = {c.old_sha for c in changes if c.old_sha} | {c.new_sha for c in changes if c.new_sha}
    indexed = queries.blob_symbols(app.db, shas)
    base: dict[int, list[dict]] = {}
    head: dict[int, list[dict]] = {}
    need_base: list[tuple[int, FileChange]] = []
    need_head: list[tuple[int, FileChange]] = []
    for i, c in enumerate(changes):
        if c.old_path:
            if c.old_sha in indexed:
                base[i] = [dict(s, path=c.old_path) for s in indexed[c.old_sha]]
            else:
                need_base.append((i, c))
        if c.new_path:
            if c.new_sha in indexed:
                head[i] = [dict(s, path=c.new_path) for s in indexed[c.new_sha]]
            else:
                need_head.append((i, c))

    def usable(data: bytes | None) -> bool:  # same limits as sync: no huge generated files, no binaries
        return data is not None and len(data) <= max_bytes and not mirror.is_binary(data)

    def parse(blobs: list[tuple[int, BlobInput]], into: dict[int, list[dict]], drop_ids: bool) -> None:
        recs = parse_blobs([b for _, b in blobs], None, ctags=app.cfg.ctags_path, keep_text=drop_ids)
        for (i, b), rec in zip(blobs, recs):
            into[i] = [dict(s, path=b.path, **({"id": None} if drop_ids else {})) for s in rec["symbols"]]

    if need_base:
        contents = ctx.base.read([c.old_sha for _, c in need_base if c.old_sha])
        parse([(i, BlobInput(sha=c.old_sha, path=c.old_path, content=contents[c.old_sha]))
               for i, c in need_base if usable(contents.get(c.old_sha))], base, drop_ids=False)
    if need_head:
        if ctx.head.read_paths is not None:
            contents = ctx.head.read_paths([c.new_path for _, c in need_head])
            blobs = [(i, BlobInput(sha=c.new_sha or f"worktree:{c.new_path}", path=c.new_path,
                                   content=contents[c.new_path]))
                     for i, c in need_head if usable(contents.get(c.new_path))]
        else:
            contents = ctx.head.read([c.new_sha for _, c in need_head if c.new_sha])
            blobs = [(i, BlobInput(sha=c.new_sha, path=c.new_path, content=contents[c.new_sha]))
                     for i, c in need_head if usable(contents.get(c.new_sha))]
        parse(blobs, head, drop_ids=True)  # not in the graph: no id to pass to other tools
    return base, head


def _key_occurrences(symbols: list[dict]) -> dict[tuple, dict]:
    seen: dict[tuple, int] = {}
    out = {}
    for s in sorted(symbols, key=lambda s: s.get("start_line") or 0):
        k = (s["qualified_name"], s["kind"])
        n = seen.get(k, 0)
        seen[k] = n + 1
        out[(*k, n)] = s
    return out


def diff_symbols(base: list[dict], head: list[dict]) -> list[dict[str, Any]]:
    """Symbol-level changes between two versions of a file (matched by qualified name + kind)."""
    b, h = _key_occurrences(base), _key_occurrences(head)
    out = []
    for k, s in h.items():
        old = b.get(k)
        if old is None:
            out.append({"status": "added", "head": s})
        else:
            sig = (old.get("signature") or "") != (s.get("signature") or "")
            # routes live in decorators/attributes above the body: compare them too
            contract = any(sorted(old.get(k) or []) != sorted(s.get(k) or []) for k in ("exposes", "consumes"))
            if old.get("body_hash") == s.get("body_hash") and not sig and not contract:
                continue
            entry = {"status": "modified", "head": s, "base": old}
            if sig:
                entry["signature_changed"] = True
            if contract:
                entry["contract_changed"] = True
            out.append(entry)
    for k, s in b.items():
        if k not in h:
            out.append({"status": "removed", "base": s})
    return out


def _nested_noise(entries: list[dict]) -> list[dict]:
    """Drop a class whose only change is that one of its members changed (the member is reported)."""
    changed_scopes = {(e.get("head") or e.get("base"))["path"] + "::" + ((e.get("head") or e.get("base")).get("scope") or "")
                      for e in entries}
    out = []
    for e in entries:
        s = e.get("head") or e.get("base")
        if e["status"] == "modified" and s["kind"] in {"class", "struct", "interface", "trait", "impl", "module",
                                                       "namespace"} \
                and f"{s['path']}::{s['qualified_name']}" in changed_scopes and not e.get("signature_changed"):
            continue
        out.append(e)
    return out


# -- review ------------------------------------------------------------------------------------------
def review(app: App, ctx: Context, duplicate_min_score: float = DEFAULT_DUPLICATE_SCORE,
           overlap_min_score: float = DEFAULT_OVERLAP_SCORE, include_tests: bool = True,
           max_symbols: int = 200) -> dict[str, Any]:
    changes = [c for c in ctx.changes if _indexable(c)]
    if not include_tests:
        changes = [c for c in changes if not queries.is_test_path(c.path)]
    other = len(ctx.changes) - len(changes)
    if len(changes) > MAX_FILES:
        ctx.warnings.append(f"{len(changes)} code files changed: only the first {MAX_FILES} are analyzed")
        changes = changes[:MAX_FILES]
    base_syms, head_syms = _load_symbols(app, ctx, changes)

    entries: list[dict[str, Any]] = []
    for i, c in enumerate(changes):
        for e in diff_symbols(base_syms.get(i, []), head_syms.get(i, [])):
            e["file"] = c
            entries.append(e)
    entries = _nested_noise(entries)
    _detect_moves(entries)

    changed_paths = {p for c in ctx.changes for p in (c.old_path, c.new_path) if p}
    out: dict[str, Any] = {
        "repo": ctx.repo["full_name"] if ctx.repo else None, "mode": ctx.mode, "head": ctx.head_label,
        "base": ctx.base_label, "merge_base": ctx.merge_base[:12],
        "files_changed": len(ctx.changes), "code_files": len(changes), "other_files": other,
        "lines_added": sum(c.added for c in ctx.changes), "lines_deleted": sum(c.deleted for c in ctx.changes),
        "diff_tokens": ctx.diff_chars // CHARS_PER_TOKEN,
    }
    counts: dict[str, int] = {}
    for e in entries:
        counts[e["status"]] = counts.get(e["status"], 0) + 1
    out["counts"] = counts
    out["signature_changes"] = sum(1 for e in entries if e.get("signature_changed"))

    sym_rows = [_entry_row(e) for e in sorted(entries, key=_entry_order)]
    if len(sym_rows) > max_symbols:
        out["symbols_truncated"] = len(sym_rows) - max_symbols
        sym_rows = sym_rows[:max_symbols]
    out["symbols"] = sym_rows
    head_by_path = {c.new_path: head_syms.get(i, []) for i, c in enumerate(changes) if c.new_path}
    out["impact"] = _impact(app, ctx, entries, changed_paths, head_by_path)
    # tests resemble each other by design: they are listed but not checked for duplication/overlap
    added = [e for e in entries if e["status"] == "added" and e["head"]["kind"] in CALLABLE_KINDS
             and (e["head"].get("loc") or 1) >= 3 and not queries.is_test_path(e["head"]["path"])]
    added.sort(key=lambda e: -(e["head"].get("loc") or 0))
    if len(added) > MAX_SIMILARITY_CHECKS:
        ctx.warnings.append(f"similarity checked for the {MAX_SIMILARITY_CHECKS} largest of {len(added)} "
                            "added symbols")
        added = added[:MAX_SIMILARITY_CHECKS]
    vectors = _vectors(app, added)
    # symbols this diff adds, removes or rewrites: matching them is a sibling, a rename or the same change
    # already merged, not a duplicate. Untouched code in a changed file still counts as existing code.
    touched = {(e[side]["path"], e[side]["qualified_name"]) for e in entries for side in ("base", "head")
               if e.get(side)}
    out["duplicates"] = _duplicates(app, ctx, added, vectors, duplicate_min_score, touched)
    out["overlap"] = _overlap(app, ctx, added, vectors, overlap_min_score)
    with_symbols = {e["file"].path for e in entries}
    untouched = [c for c in changes if c.path not in with_symbols and (c.added or c.deleted)]
    if untouched:
        out["files_without_symbol_changes"] = len(untouched)
    out["contracts"] = _contracts(app, ctx, entries)
    if app.index_version < 4:
        ctx.warnings.append("index built before version 4: no clone hashes or endpoints for indexed code "
                            "(run `org-code-graph sync --reindex`)")
    if ctx.warnings:
        out["warnings"] = ctx.warnings
    return out


def _entry_order(e: dict) -> tuple:
    rank = {"removed": 0, "modified": 1, "moved": 2, "added": 3}
    s = e.get("head") or e.get("base")
    return (e["file"].path, rank.get(e["status"], 9), s.get("start_line") or 0)


def _detect_moves(entries: list[dict]) -> None:
    """A removed symbol re-added with the same body in another file is ``moved``."""
    added = {}
    for e in entries:
        if e["status"] == "added" and e["head"].get("body_hash"):
            added.setdefault((e["head"]["qualified_name"], e["head"]["kind"], e["head"]["body_hash"]), []).append(e)
    for e in [e for e in entries if e["status"] == "removed" and e["base"].get("body_hash")]:
        k = (e["base"]["qualified_name"], e["base"]["kind"], e["base"]["body_hash"])
        if added.get(k):
            target = added[k].pop(0)
            target["status"] = "moved"
            target["base"] = e["base"]
            e["status"] = "_drop"
    entries[:] = [e for e in entries if e["status"] != "_drop"]


def _entry_row(e: dict) -> dict[str, Any]:
    s = e.get("head") or e.get("base")
    row = {"status": e["status"], "kind": s["kind"], "qualified_name": s["qualified_name"],
           "signature": s.get("signature"), "path": s["path"], "start_line": s.get("start_line"),
           "end_line": s.get("end_line"), "id": s.get("id")}
    if e.get("signature_changed"):
        row["old_signature"] = e["base"].get("signature")
    if e["status"] == "moved":
        row["from_path"] = e["base"]["path"]
    if e.get("contract_changed"):
        row["contract_changed"] = True
    if e["status"] == "modified":
        row["loc"] = s.get("loc")
    return row


# -- impact: callers on the default branch ------------------------------------------------------
def _impact(app: App, ctx: Context, entries: list[dict], changed_paths: set[str],
            head_by_path: dict[str, list[dict]]) -> list[dict[str, Any]]:
    """Callers on the indexed default branch of every modified, removed or moved symbol.

    A caller in a file the diff also changes counts as updated only when the new version of that caller no longer
    calls the name (for a removed symbol) or still exists; a caller whose file changed for another reason and still
    calls a removed function is reported as a break.
    """
    if ctx.repo is None:
        return []
    default = ctx.repo.get("default_branch")
    if not default:
        return []
    branch_id = f"{ctx.repo['id']}@{default}"
    targets = [e for e in entries if e["status"] in ("modified", "removed", "moved")
               and (e.get("base") or {}).get("kind") not in {"module", "namespace", "impl"}]
    if not targets:
        return []
    names = {e["base"]["name"] for e in targets}
    callers = queries.branch_callers(app.db, branch_id, names)
    defs = queries.branch_definitions(app.db, branch_id, names)
    new_path = {c.old_path: c.new_path for c in ctx.changes if c.old_path}
    resolved: dict[tuple[str, str], list[dict]] = {}
    out = []
    for e in targets:
        b = e["base"]
        outside, inside = [], 0
        for row in callers:
            if b["name"] not in row["hits"]:
                continue
            key = (b["name"], row["path"])
            if key not in resolved:
                resolved[key] = queries._resolve(b["name"], row["path"], defs)
            cands = resolved[key]
            if not any(c["path"] == b["path"] and c["qualified_name"] == b["qualified_name"] for c in cands):
                continue
            if row["id"] == b.get("id") or (row["path"] == b["path"] and row["qualified_name"] == b["qualified_name"]):
                continue
            caller = {"qualified_name": row["qualified_name"], "kind": row["kind"], "path": row["path"],
                      "start_line": row["start_line"], "id": row["id"],
                      **({"ambiguous": len(cands)} if len(cands) > 1 else {})}
            if row["path"] in changed_paths:
                if e["status"] == "removed" and _still_calls(row, b["name"], new_path, head_by_path):
                    outside.append(dict(caller, in_diff=True))  # its file changed, the call did not go away
                else:
                    inside += 1
                continue
            if e["status"] == "moved" and row["path"] == e["base"]["path"]:
                continue
            outside.append(caller)
        if not outside and not inside:
            continue
        risk = ("removed but still called" if e["status"] == "removed" and outside else
                "moved: check imports" if e["status"] == "moved" and outside else
                "signature changed: check call sites" if e.get("signature_changed") and outside else
                "behavior changed for these callers" if outside else "all callers updated in this diff")
        outside.sort(key=lambda c: (bool(c.get("ambiguous")), c["path"]))
        out.append({"status": e["status"], "qualified_name": b["qualified_name"], "kind": b["kind"],
                    "path": b["path"], "risk": risk, "callers_outside_diff": len(outside),
                    "callers_in_diff": inside, "callers": outside[:MAX_CALLERS_LISTED],
                    **({"more_callers": len(outside) - MAX_CALLERS_LISTED} if len(outside) > MAX_CALLERS_LISTED
                       else {})})
    rank = {"removed but still called": 0, "signature changed: check call sites": 1, "moved: check imports": 2}

    def order(r: dict) -> tuple:
        only_ambiguous = all(c.get("ambiguous") for c in r["callers"]) if r["callers"] else True
        return (rank.get(r["risk"], 3), only_ambiguous, -r["callers_outside_diff"])

    out.sort(key=order)
    return out


def _still_calls(row: dict, name: str, new_path: dict[str, str | None], head_by_path: dict[str, list[dict]]) -> bool:
    """Whether the head version of caller ``row`` (same qualified name, possibly in a renamed file) calls ``name``."""
    path = new_path.get(row["path"], row["path"])
    if path is None:  # the caller's file was deleted
        return False
    return any(s["qualified_name"] == row["qualified_name"] and name in (s.get("calls") or [])
               for s in head_by_path.get(path, []))


# -- duplicates / overlap -------------------------------------------------------------------------
def _vectors(app: App, entries: list[dict]) -> dict[int, list[float]]:
    """Embeddings of the added symbols: stored ones from the graph, the others (not indexed yet) computed now."""
    ids = [e["head"]["id"] for e in entries if e["head"].get("id")]
    stored = queries.symbol_embeddings(app.db, ids) if ids else {}
    out = {n: stored[e["head"]["id"]] for n, e in enumerate(entries) if e["head"].get("id") in stored}
    todo = [(n, e["head"]["_text"]) for n, e in enumerate(entries) if n not in out and e["head"].get("_text")]
    if todo:
        for (n, _), v in zip(todo, app.embedder.embed([t for _, t in todo])):
            out[n] = v
    return out


def _is_self(ctx: Context, e: dict, repo: str | None, path: str | None, qualified_name: str | None) -> bool:
    """The symbol itself as indexed (same repo, path and name): not a duplicate of itself."""
    s = e["head"]
    here = ctx.repo["full_name"] if ctx.repo else None
    return repo == here and qualified_name == s["qualified_name"] and path in (s["path"], (e.get("base") or {}).get("path"))


def _duplicates(app: App, ctx: Context, added: list[dict], vectors: dict[int, list[float]],
                min_score: float, touched: set[tuple[str, str]]) -> list[dict[str, Any]]:
    clones = queries.shape_matches(app.db, [e["head"].get("shape_hash") for e in added])
    # a shape shared by many symbols is boilerplate (DTO constructors, component skeletons), not a copy
    clones = {h: rows for h, rows in clones.items() if len({r["id"] for r in rows}) <= MAX_SHAPE_GROUP}
    here = ctx.repo["full_name"] if ctx.repo else None
    # similar matches of symbols already in the graph come from their SIMILAR_TO edges (one traversal);
    # symbols the graph does not have (a worktree's uncommitted code) and databases indexed before the
    # edges existed fall back to one vector search per symbol
    # Only symbols whose own search ran at sync (sim_done: default-branch candidates) have complete edges;
    # a synced feature branch's new symbols, short ones and scores below the store floor use the search.
    edge_matches: dict[str, list[dict[str, Any]]] = {}
    indexed = [e["head"]["id"] for e in added if e["head"].get("id")]
    done: set[str] = set()
    if indexed and min_score >= queries.SIMILARITY_STORE_MIN_SCORE:
        done = queries.similarity_done(app.db, indexed)
    if done:
        for m in queries.similar_matches(app.db, done, min_score):
            edge_matches.setdefault(m.pop("sid"), []).append(m)

    def skip(e: dict, repo: str, path: str, qn: str, seen: set) -> bool:
        # files this diff writes (siblings of the added code, or the same change already merged) and tests
        # are not "existing code elsewhere"
        return (_is_self(ctx, e, repo, path, qn) or (repo, qn) in seen or queries.is_test_path(path or "")
                or (repo == here and (path, qn) in touched))

    out = []
    for n, e in enumerate(added):
        s = e["head"]
        matches: list[dict[str, Any]] = []
        seen: set[tuple[str, str]] = set()
        for c in clones.get(s.get("shape_hash") or "", []):
            if skip(e, c["repo"], c["path"], c["qualified_name"], seen):
                continue
            seen.add((c["repo"], c["qualified_name"]))
            matches.append({"match": "clone", "score": 1.0, **{k: c[k] for k in ("repo", "path", "qualified_name", "kind",
                                                              "signature", "start_line", "id")}})
        if s.get("id") in done:
            for m in edge_matches.get(s["id"], []):
                if skip(e, m["repo"], m["path"], m["qualified_name"], seen):
                    continue
                seen.add((m["repo"], m["qualified_name"]))
                matches.append({"match": "similar", "score": m["score"], "repo": m["repo"], "path": m["path"],
                                "qualified_name": m["qualified_name"], "kind": m["kind"],
                                "signature": m.get("signature"), "start_line": m.get("start_line"), "id": m["id"]})
        elif n in vectors:
            for h in queries.find_similar_implementations(app.db, vectors[n], top_k=MAX_MATCHES + 3, branches="main"):
                if h["score"] < min_score:
                    continue
                loc = next((lc for lc in h["locations"]
                            if not skip(e, h["repo"], lc["path"], h["qualified_name"], seen)), None)
                if loc is None:
                    continue
                seen.add((h["repo"], h["qualified_name"]))
                matches.append({"match": "similar", "score": h["score"], "repo": h["repo"], "path": loc["path"],
                                "qualified_name": h["qualified_name"], "kind": h["kind"],
                                "signature": h.get("signature"), "start_line": h["start_line"], "id": h["id"]})
        if matches:
            out.append({"qualified_name": s["qualified_name"], "kind": s["kind"], "path": s["path"],
                        "start_line": s.get("start_line"), "matches": matches[:MAX_MATCHES]})
    return out


def _overlap(app: App, ctx: Context, added: list[dict], vectors: dict[int, list[float]],
             min_score: float) -> list[dict[str, Any]]:
    here = ctx.repo["full_name"] if ctx.repo else None
    out = []
    for n, e in enumerate(added):
        if n not in vectors:
            continue
        hits = queries.check_branch_overlap(app.db, vectors[n], top_k=MAX_MATCHES + 2, min_score=min_score,
                                            ignore_branches=app.cfg.overlap_ignore_branches)
        matches = []
        for h in hits:
            locs = [l for l in h["locations"] if not (h["repo"] == here and l["branch"] == ctx.head_branch)
                    and not queries.is_test_path(l["path"] or "")]
            if not locs:
                continue
            l = locs[0]
            matches.append({"score": h["score"], "repo": h["repo"], "branch": l["branch"], "author": l.get("author"),
                            "updated_at": str(l.get("updated_at") or "")[:10], "status": l.get("status"),
                            "path": l["path"], "qualified_name": h["qualified_name"], "kind": h["kind"],
                            "id": h["id"]})
        if matches:
            out.append({"qualified_name": e["head"]["qualified_name"], "path": e["head"]["path"],
                        "matches": matches[:MAX_MATCHES]})
    return out


# -- contracts -----------------------------------------------------------------------------------------
def _group_by_key(rows: list[dict[str, Any]]) -> dict[str, list[dict[str, Any]]]:
    out: dict[str, list[dict[str, Any]]] = {}
    for r in rows:
        out.setdefault(r["key"], []).append(r)
    return out


def _contracts(app: App, ctx: Context, entries: list[dict]) -> dict[str, Any]:
    # per endpoint key: is it exposed before / after the change (a handler renamed or moved keeps exposing it)
    before: dict[str, dict] = {}
    after: dict[str, dict] = {}
    modified: set[str] = set()
    consumed_new: dict[str, dict[str, Any]] = {}
    for e in entries:
        for key in (e.get("base") or {}).get("exposes") or []:
            before.setdefault(key, e["base"])
        for key in (e.get("head") or {}).get("exposes") or []:
            after.setdefault(key, e["head"])
            if e["status"] in ("modified", "moved"):
                modified.add(key)
        s = e.get("head") or e.get("base")
        new_consumes = set((e.get("head") or {}).get("consumes") or []) - set((e.get("base") or {}).get("consumes") or [])
        for key in new_consumes:
            consumed_new.setdefault(key, {"key": key, "qualified_name": s["qualified_name"], "path": s["path"]})
    exposed: dict[str, dict[str, Any]] = {}
    for key in sorted(set(before) | set(after)):
        if key in after and key in before:
            if key not in modified and after[key].get("body_hash") == before[key].get("body_hash"):
                continue  # same handler, same body: only moved around
            status = "handler modified"
        else:
            status = "added" if key in after else "removed"
        sym = after.get(key) or before[key]
        exposed[key] = {"key": key, "status": status, "qualified_name": sym["qualified_name"], "path": sym["path"]}
    if not exposed and not consumed_new:
        return {}
    here = ctx.repo["full_name"] if ctx.repo else None
    changed = {p for c in ctx.changes for p in (c.old_path, c.new_path) if p}
    out: dict[str, Any] = {}
    if exposed:
        # consumers on default branches, plus this branch's own (other branches' WIP would be noise);
        # the endpoint-key matching (method compatibility, {} wildcards, base-URL suffixes) runs in
        # Cypher over EXPOSES/CONSUMES edges and e.method/e.path — one query for all exposed keys.
        # (The before/after set difference above stays in Python: the base side is a merge-base
        # commit, not an indexed branch, so NOT EXISTS over branches cannot express it.)
        branch = (here, ctx.head_branch) if ctx.head_branch else None
        consumers_by_key = _group_by_key(queries.matching_endpoints(app.db, exposed.keys(), "CONSUMES",
                                                                    default_only=True, branch=branch))
        rows = []
        for key, info in exposed.items():
            users, seen = [], set()
            for c in consumers_by_key.get(key, []):
                if (c["repo"], c["qualified_name"]) in seen or (c["repo"] == here and c["path"] in changed):
                    continue
                seen.add((c["repo"], c["qualified_name"]))
                users.append({"repo": c["repo"], "branch": None if c["is_default"] else c["branch"],
                              "path": c["path"], "qualified_name": c["qualified_name"],
                              "start_line": c["start_line"], "id": c["id"], "calls": c["endpoint_key"],
                              **({"fuzzy": True} if c.get("fuzzy") else {})})
            users.sort(key=lambda u: (u.get("fuzzy", False), u["repo"] == here, u["repo"], u["path"]))
            info = dict(info, consumers=users[:MAX_CALLERS_LISTED], consumer_count=len(users))
            if info["status"] == "removed" and users:
                info["risk"] = "endpoint removed but still consumed"
            elif info["status"] == "handler modified" and users:
                info["risk"] = "consumers may be affected"
            rows.append(info)
        rows.sort(key=lambda r: (r.get("risk") is None, r["key"]))
        out["exposed"] = rows
    if consumed_new:
        has_exposers = app.db.query("MATCH (:Endpoint)<-[:EXPOSES]-(:Symbol) RETURN count(*) AS n")[0]["n"] > 0
        unmatched, matched = [], []
        for key, info in sorted(consumed_new.items()):
            # best exposer: exact (non-fuzzy) beats fuzzy, default branch beats not — the query joins,
            # Python ranks the few candidates it returns
            candidates = queries.matching_endpoints(app.db, [key], "EXPOSES", default_only=False)
            best = max(candidates, key=lambda x: (not x.get("fuzzy"), bool(x["is_default"])), default=None)
            if best is not None:
                matched.append(dict(info, served_by={"repo": best["repo"], "branch": best["branch"],
                                                     "path": best["path"], "qualified_name": best["qualified_name"],
                                                     "id": best["id"], "endpoint": best["endpoint_key"]}))
            else:
                unmatched.append(info)
        out["consumed"] = matched
        if has_exposers:
            out["consumed_unmatched"] = unmatched
        elif unmatched:
            out["consumed_unverified"] = unmatched
    return out


def review_changes(app: App, repo: str | None = None, branch: str | None = None, path: str | None = None,
                   base: str | None = None, duplicate_min_score: float = DEFAULT_DUPLICATE_SCORE,
                   overlap_min_score: float = DEFAULT_OVERLAP_SCORE, include_tests: bool = True,
                   max_symbols: int = 200) -> dict[str, Any]:
    """Entry point: ``repo`` + ``branch`` (indexed branch, read from the mirror) or ``path`` (local working tree,
    including uncommitted and untracked files; ``repo`` optional to pick the indexed repository)."""
    try:
        if path:
            ctx = worktree_context(app, path, base=base, repo=repo)
        elif repo and branch:
            ctx = branch_context(app, repo, branch, base=base)
        else:
            return {"error": "pass repo + branch (an indexed branch) or path (a local working tree)"}
        return review(app, ctx, duplicate_min_score=duplicate_min_score, overlap_min_score=overlap_min_score,
                      include_tests=include_tests, max_symbols=max_symbols)
    except (ReviewError, mirror.GitError, subprocess.SubprocessError) as e:
        return {"error": str(e)}

"""Bare mirrors + git plumbing (no checkouts)."""

from __future__ import annotations

import base64
import os
import subprocess
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

EXCLUDED_DIRS = {
    "node_modules", ".git", "vendor", "dist", "build", "target", ".venv", "venv", "__pycache__",
    ".next", ".nuxt", "coverage", "bower_components", ".idea", ".vscode", "Pods", ".gradle",
    "third_party", "site-packages", ".terraform", "out", "bin", "obj",
}
EXCLUDED_SUFFIXES = (
    ".lock", ".min.js", ".min.css", ".map", ".png", ".jpg", ".jpeg", ".gif", ".ico", ".svg",
    ".webp", ".bmp", ".pdf", ".zip", ".gz", ".tgz", ".bz2", ".xz", ".7z", ".rar", ".jar", ".war",
    ".class", ".so", ".dylib", ".dll", ".exe", ".bin", ".o", ".a", ".pyc", ".woff", ".woff2",
    ".ttf", ".eot", ".otf", ".mp3", ".mp4", ".mov", ".avi", ".wav", ".db", ".sqlite", ".rl",
    ".pb", ".onnx", ".pt", ".h5", ".parquet", ".npy", ".pkl", ".snap",
)
EXCLUDED_FILES = {"package-lock.json", "yarn.lock", "pnpm-lock.yaml", "poetry.lock", "Cargo.lock",
                  "go.sum", "composer.lock", "Gemfile.lock", "uv.lock", "Pipfile.lock"}
DEFAULT_MAX_FILE_BYTES = 512 * 1024


class GitError(RuntimeError):
    pass


@dataclass
class BranchInfo:
    name: str
    commit_sha: str
    updated_at: str
    author: str
    author_email: str
    is_default: bool


@dataclass
class TreeEntry:
    path: str
    sha: str
    size: int


def _auth_args(token: str | None, provider: str | None) -> list[str]:
    if not token:
        return []
    user = "oauth2" if provider == "gitlab" else "x-access-token"
    basic = base64.b64encode(f"{user}:{token}".encode()).decode()
    return ["-c", f"http.extraHeader=Authorization: Basic {basic}"]


def git(repo: str | Path | None, *args: str, auth: list[str] | None = None, input: bytes | None = None,
        timeout: int = 1800) -> bytes:
    cmd = ["git", *(auth or [])]
    if repo is not None:
        cmd += ["--git-dir", str(repo)]
    cmd += list(args)
    env = {**os.environ, "GIT_TERMINAL_PROMPT": "0", "GIT_ASKPASS": "true"}
    proc = subprocess.run(cmd, capture_output=True, input=input, timeout=timeout, env=env)
    if proc.returncode != 0:
        # never leak auth headers into error messages
        safe = [c for c in cmd if not c.startswith("http.extraHeader")]
        raise GitError(f"{' '.join(safe)} failed: {proc.stderr.decode(errors='replace').strip()}")
    return proc.stdout


def ensure_mirror(url: str, path: str | Path, token: str | None = None, provider: str | None = None) -> Path:
    """Bare clone tracking only ``refs/heads/*`` (skips PR/MR refs), then fetch --prune."""
    path = Path(path)
    auth = _auth_args(token, provider)
    if not (path / "HEAD").exists():
        path.parent.mkdir(parents=True, exist_ok=True)
        git(None, "clone", "--bare", "--quiet", url, str(path), auth=auth)
        git(path, "config", "remote.origin.fetch", "+refs/heads/*:refs/heads/*")
    else:
        git(path, "remote", "set-url", "origin", url)
    git(path, "fetch", "--prune", "--quiet", "origin", "+refs/heads/*:refs/heads/*", auth=auth)
    _refresh_default_head(path, auth)
    return path


def _refresh_default_head(path: Path, auth: list[str]) -> None:
    try:
        out = git(path, "ls-remote", "--symref", "origin", "HEAD", auth=auth).decode()
    except GitError:
        return
    for line in out.splitlines():
        if line.startswith("ref: ") and line.endswith("\tHEAD"):
            ref = line[5:].split("\t")[0]
            git(path, "symbolic-ref", "HEAD", ref)
            return


def default_branch(repo_path: str | Path) -> str | None:
    try:
        ref = git(repo_path, "symbolic-ref", "--quiet", "HEAD").decode().strip()
    except GitError:
        return None
    return ref.removeprefix("refs/heads/")


def list_branches(repo_path: str | Path, default: str | None = None) -> list[BranchInfo]:
    default = default or default_branch(repo_path)
    fmt = "%(refname:short)%00%(objectname)%00%(committerdate:iso-strict)%00%(authorname)%00%(authoremail)"
    out = git(repo_path, "for-each-ref", f"--format={fmt}", "refs/heads").decode("utf-8", "replace")
    branches = []
    for line in out.splitlines():
        parts = line.split("\x00")
        if len(parts) != 5:
            continue
        name, sha, date, author, email = parts
        branches.append(BranchInfo(name=name, commit_sha=sha, updated_at=date, author=author,
                                   author_email=email.strip("<>"), is_default=(name == default)))
    return branches


def is_indexable(path: str, size: int, max_bytes: int = DEFAULT_MAX_FILE_BYTES) -> bool:
    if size > max_bytes or size == 0:
        return False
    p = PurePosixPath(path)
    if p.name in EXCLUDED_FILES or p.name.lower().endswith(EXCLUDED_SUFFIXES):
        return False
    return not any(part in EXCLUDED_DIRS for part in p.parts[:-1])


def list_tree_blobs(repo_path: str | Path, commit_sha: str,
                    max_bytes: int = DEFAULT_MAX_FILE_BYTES) -> list[TreeEntry]:
    out = git(repo_path, "ls-tree", "-r", "-z", "--long", "--full-tree", commit_sha)
    entries = []
    for rec in out.split(b"\x00"):
        if not rec:
            continue
        meta, _, path_b = rec.partition(b"\t")
        mode, otype, sha, size = meta.decode().split()
        if otype != "blob" or mode in {"120000", "160000"} or size == "-":
            continue
        path = path_b.decode("utf-8", "replace")
        if is_indexable(path, int(size), max_bytes):
            entries.append(TreeEntry(path=path, sha=sha, size=int(size)))
    return entries


def read_blob(repo_path: str | Path, blob_sha: str) -> bytes:
    return git(repo_path, "cat-file", "-p", blob_sha)


def read_blobs(repo_path: str | Path, shas: list[str]) -> dict[str, bytes]:
    """Read many blobs in a single ``git cat-file --batch`` process."""
    if not shas:
        return {}
    out = git(repo_path, "cat-file", "--batch", input=("\n".join(shas) + "\n").encode())
    result: dict[str, bytes] = {}
    pos = 0
    while pos < len(out):
        nl = out.index(b"\n", pos)
        header = out[pos:nl].decode().split()
        pos = nl + 1
        if len(header) < 3 or header[1] == "missing":
            continue
        sha, size = header[0], int(header[2])
        result[sha] = out[pos : pos + size]
        pos += size + 1  # trailing newline
    return result


def is_binary(content: bytes) -> bool:
    return b"\x00" in content[:8000]

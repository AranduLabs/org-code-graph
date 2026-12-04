"""YAML + environment configuration."""

from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

DEFAULT_CONFIG_FILE = "org-code-graph.yaml"
# long-lived branches that are not work in progress (excluded from overlap detection)
DEFAULT_IGNORE_BRANCHES = ("stable", "*-stable", "*-maintenance", "maintenance/*", "release", "release/*",
                           "release-*", "releases/*", "gh-pages", "dependabot/*", "renovate/*")


@dataclass
class SourceConfig:
    provider: str  # github | gitlab | local
    org: str | None = None  # GitHub org / GitLab group
    user: str | None = None
    repos: list[str] = field(default_factory=list)  # explicit owner/name, URLs or local paths
    token_env: str | None = None
    base_url: str | None = None
    include: list[str] = field(default_factory=list)  # fnmatch globs on repo name / full_name
    exclude: list[str] = field(default_factory=list)
    include_archived: bool = False
    include_forks: bool = False

    @property
    def token(self) -> str | None:
        env = self.token_env or {"github": "GITHUB_TOKEN", "gitlab": "GITLAB_TOKEN"}.get(self.provider)
        return os.environ.get(env) if env else None


@dataclass
class Config:
    db_path: str = ".org-code-graph/graph"
    cache_dir: str = ".org-code-graph"
    sync_interval_minutes: float = 15
    max_file_kb: int = 512
    prune_missing_repos: bool = False
    overlap_ignore_branches: list[str] = field(default_factory=lambda: list(DEFAULT_IGNORE_BRANCHES))
    embedding_backend: str = "fastembed"  # fastembed | hash (offline/testing)
    embedding_model: str = "BAAI/bge-small-en-v1.5"
    ctags_path: str | None = None
    sources: list[SourceConfig] = field(default_factory=list)
    path: Path | None = None


def parse_interval(value: str | int | float | None) -> float | None:
    """'15m' | '1h' | '30s' | 15 (minutes) -> minutes."""
    if value is None:
        return None
    if isinstance(value, (int, float)):
        return float(value)
    m = re.fullmatch(r"\s*(\d+(?:\.\d+)?)\s*([smhd]?)\s*", str(value))
    if not m:
        raise ValueError(f"invalid interval: {value!r} (use e.g. 30s, 15m, 1h)")
    n, unit = float(m.group(1)), m.group(2) or "m"
    return n * {"s": 1 / 60, "m": 1, "h": 60, "d": 1440}[unit]


def _expand(value: str) -> str:
    return os.path.expandvars(os.path.expanduser(value))


def load_config(path: str | Path | None = None) -> Config:
    """Load ``path`` (default ``./org-code-graph.yaml`` if present). Env overrides: ORG_CODE_GRAPH_DB, ORG_CODE_GRAPH_CACHE."""
    p = Path(path) if path else Path(DEFAULT_CONFIG_FILE)
    raw: dict[str, Any] = {}
    if p.exists():
        raw = yaml.safe_load(p.read_text()) or {}
    elif path:
        raise FileNotFoundError(f"config not found: {p}")
    base = p.resolve().parent if p.exists() else Path.cwd()

    def rel(v: str) -> str:
        v = _expand(v)
        return v if v == ":memory:" or os.path.isabs(v) else str(base / v)

    db = raw.get("database") or {}
    sync = raw.get("sync") or {}
    emb = raw.get("embeddings") or {}
    overlap = raw.get("overlap") or {}
    cfg = Config(
        db_path=rel(os.environ.get("ORG_CODE_GRAPH_DB") or db.get("path") or ".org-code-graph/graph"),
        cache_dir=rel(os.environ.get("ORG_CODE_GRAPH_CACHE") or raw.get("cache_dir") or ".org-code-graph"),
        sync_interval_minutes=parse_interval(sync.get("interval_minutes", sync.get("interval", 15))) or 15,
        max_file_kb=int(sync.get("max_file_kb", 512)),
        prune_missing_repos=bool(sync.get("prune_missing_repos", False)),
        overlap_ignore_branches=[str(b) for b in overlap["ignore_branches"]] if overlap.get("ignore_branches")
        is not None else list(DEFAULT_IGNORE_BRANCHES),
        embedding_backend=emb.get("backend", "fastembed"),
        embedding_model=emb.get("model", "BAAI/bge-small-en-v1.5"),
        ctags_path=raw.get("ctags_path"),
        path=p if p.exists() else None,
    )
    for s in raw.get("sources") or []:
        provider = str(s.get("provider", "github")).lower()
        repos = [str(r) for r in s.get("repos") or []]
        if provider == "local":
            repos = [r if "://" in r or r.startswith("git@") else rel(r) for r in repos]
        cfg.sources.append(SourceConfig(
            provider=provider, org=s.get("org") or s.get("group"), user=s.get("user"), repos=repos,
            token_env=s.get("token_env"), base_url=s.get("base_url"),
            include=list(s.get("include") or []), exclude=list(s.get("exclude") or []),
            include_archived=bool(s.get("include_archived", False)),
            include_forks=bool(s.get("include_forks", False)),
        ))
    return cfg


EXAMPLE_CONFIG = """\
# org-code-graph configuration
database:
  # Directory store (lets read-only CLI commands run while `serve`/`watch` hold the writer).
  # A single-file `.rl` path also works but is exclusive to one process.
  path: .org-code-graph/graph
cache_dir: .org-code-graph          # bare mirrors live in <cache_dir>/repos

embeddings:
  backend: fastembed           # fastembed (BAAI/bge-small-en-v1.5, 384 dims) | hash (offline demo)
  model: BAAI/bge-small-en-v1.5
  # Docstrings/comments not in English (e.g. Spanish)? Use a multilingual model (pick it before the first sync:
  # changing the model needs a new database, or `sync --reindex` if the dimension is the same):
  # model: sentence-transformers/paraphrase-multilingual-MiniLM-L12-v2

sync:
  interval_minutes: 15         # used by `watch` and `serve --sync-interval`
  max_file_kb: 512             # skip larger files
  prune_missing_repos: false   # drop repos no longer returned by the sources

overlap:
  # Long-lived branches that are NOT work in progress: excluded from `overlap`, the MCP
  # `check_branch_overlap` tool and `viz wip`. Shell-style globs; use [] to consider every branch.
  ignore_branches: [stable, "*-stable", "*-maintenance", "maintenance/*", release, "release/*",
                    "release-*", "releases/*", gh-pages, "dependabot/*", "renovate/*"]

# ctags_path: /opt/homebrew/bin/ctags   # Universal Ctags (auto-detected)

sources:
  - provider: github
    org: my-org                # or `user: someone`
    token_env: GITHUB_TOKEN
    include: []                # optional globs, e.g. ["api-*"]
    exclude: []
    include_archived: false
    include_forks: false

  # - provider: gitlab
  #   group: my-group           # subgroups included
  #   base_url: https://gitlab.com
  #   token_env: GITLAB_TOKEN

  # - provider: github
  #   repos: [octocat/Hello-World]

  # - provider: local           # any git URL or local path, no provider API
  #   repos: [../some-repo]
"""

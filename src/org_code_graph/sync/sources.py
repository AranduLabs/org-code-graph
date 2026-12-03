"""Resolve configured sources into concrete repositories."""

from __future__ import annotations

import fnmatch
import logging

from org_code_graph.config import Config, SourceConfig
from org_code_graph.git.providers.base import Provider, RepoInfo, local_repo
from org_code_graph.git.providers.github import GitHubProvider
from org_code_graph.git.providers.gitlab import GitLabProvider

log = logging.getLogger(__name__)


def make_provider(src: SourceConfig) -> Provider:
    if src.provider == "github":
        return GitHubProvider(token=src.token, base_url=src.base_url)
    if src.provider == "gitlab":
        return GitLabProvider(token=src.token, base_url=src.base_url)
    raise ValueError(f"unknown provider: {src.provider}")


def _keep(repo: RepoInfo, src: SourceConfig) -> bool:
    if repo.archived and not src.include_archived:
        return False
    if repo.fork and not src.include_forks:
        return False
    names = (repo.name, repo.full_name)
    if src.include and not any(fnmatch.fnmatch(n, g) for g in src.include for n in names):
        return False
    return not any(fnmatch.fnmatch(n, g) for g in src.exclude for n in names)


def resolve_source(src: SourceConfig, provider: Provider | None = None) -> list[RepoInfo]:
    if src.provider == "local":
        return [local_repo(r, org=src.org) for r in src.repos]
    provider = provider or make_provider(src)
    repos: list[RepoInfo] = []
    if src.org:
        repos += provider.list_repos(src.org, kind="org")
    if src.user:
        repos += provider.list_repos(src.user, kind="user")
    for full_name in src.repos:
        repos.append(provider.get_repo(full_name))
    return [r for r in repos if _keep(r, src) or r.full_name in src.repos]


def resolve_repos(cfg: Config, only: str | None = None) -> list[RepoInfo]:
    """All repos of all sources (deduplicated by id); ``only`` filters by id/name/full_name."""
    seen: dict[str, RepoInfo] = {}
    for src in cfg.sources:
        for repo in resolve_source(src):
            seen.setdefault(repo.id, repo)
    repos = list(seen.values())
    if only:
        repos = [r for r in repos if only in (r.id, r.name, r.full_name)]
    return repos

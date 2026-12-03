"""Provider abstraction (GitHub / GitLab / local)."""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass, field


@dataclass
class OrgInfo:
    id: str
    name: str
    provider: str


@dataclass
class RepoInfo:
    id: str  # "{provider}:{full_name}"
    name: str
    full_name: str
    clone_url: str
    provider: str
    url: str | None = None  # web url
    default_branch: str | None = None
    description: str | None = None
    topics: list[str] = field(default_factory=list)
    languages: list[dict] = field(default_factory=list)  # [{name, percentage 0-100, bytes?}]
    org: OrgInfo | None = None
    archived: bool = False
    fork: bool = False
    token: str | None = field(default=None, repr=False)


class Provider(ABC):
    name: str

    @abstractmethod
    def list_repos(self, owner: str, kind: str = "org") -> list[RepoInfo]:
        """List repositories of an org/group (``kind="org"``) or user (``kind="user"``)."""

    @abstractmethod
    def get_repo(self, full_name: str) -> RepoInfo:
        """Fetch a single repository by ``owner/name`` (GitLab: full path)."""


def normalize_percentages(byte_counts: dict[str, int]) -> list[dict]:
    """GitHub-style ``{lang: bytes}`` -> ``[{name, percentage, bytes}]`` summing to ~100."""
    total = sum(byte_counts.values())
    if total <= 0:
        return []
    return sorted(
        ({"name": k, "bytes": int(v), "percentage": round(100.0 * v / total, 2)} for k, v in byte_counts.items()),
        key=lambda l: -l["percentage"],
    )


def local_repo(path: str, full_name: str | None = None, org: str | None = None, **kw) -> RepoInfo:
    """A repo backed by a local path or arbitrary git URL (no provider API).

    ``org`` groups local repos under an ``(:Organization {id: "local:<org>"})``.
    """
    from pathlib import Path

    name = full_name or Path(path.rstrip("/")).name.removesuffix(".git")
    if org and not full_name:
        name = f"{org}/{name}"
    org_info = OrgInfo(id=f"local:{org}", name=org, provider="local") if org else None
    return RepoInfo(id=f"local:{name}", name=name.split("/")[-1], full_name=name, clone_url=path,
                    provider="local", url=path, org=org_info, **kw)

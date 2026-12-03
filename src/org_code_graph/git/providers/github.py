"""GitHub REST provider."""

from __future__ import annotations

import httpx

from org_code_graph.git.providers.base import OrgInfo, Provider, RepoInfo, normalize_percentages

API = "https://api.github.com"


class GitHubProvider(Provider):
    name = "github"

    def __init__(self, token: str | None = None, base_url: str | None = None,
                 client: httpx.Client | None = None, fetch_languages: bool = True):
        self.token = token
        self.base_url = (base_url or API).rstrip("/")
        headers = {"Accept": "application/vnd.github+json", "X-GitHub-Api-Version": "2022-11-28",
                   "User-Agent": "org-code-graph"}
        if token:
            headers["Authorization"] = f"Bearer {token}"
        self.client = client or httpx.Client(headers=headers, timeout=30,
                                             transport=httpx.HTTPTransport(retries=2))
        if client is not None:
            self.client.headers.update(headers)
        self.fetch_languages = fetch_languages

    def _paginate(self, url: str, params: dict | None = None) -> list[dict]:
        items: list[dict] = []
        next_url: str | None = url
        next_params = {"per_page": 100, **(params or {})}
        while next_url:
            resp = self.client.get(next_url, params=next_params)
            resp.raise_for_status()
            items.extend(resp.json())
            next_url = resp.links.get("next", {}).get("url")
            next_params = None  # the next link already carries the query string
        return items

    def list_repos(self, owner: str, kind: str = "org") -> list[RepoInfo]:
        if kind == "org":
            raw = self._paginate(f"{self.base_url}/orgs/{owner}/repos", {"type": "all"})
        else:
            raw = self._paginate(f"{self.base_url}/users/{owner}/repos", {"type": "owner"})
        return [self._to_repo(r) for r in raw]

    def get_repo(self, full_name: str) -> RepoInfo:
        resp = self.client.get(f"{self.base_url}/repos/{full_name}")
        resp.raise_for_status()
        return self._to_repo(resp.json())

    def languages(self, full_name: str) -> list[dict]:
        resp = self.client.get(f"{self.base_url}/repos/{full_name}/languages")
        resp.raise_for_status()
        return normalize_percentages(resp.json())

    def _to_repo(self, r: dict) -> RepoInfo:
        owner = r.get("owner") or {}
        org = OrgInfo(id=f"github:{owner.get('login')}", name=owner.get("login", ""), provider="github") \
            if owner.get("login") else None
        info = RepoInfo(
            id=f"github:{r['full_name']}", name=r["name"], full_name=r["full_name"],
            clone_url=r.get("clone_url") or f"https://github.com/{r['full_name']}.git", provider="github",
            url=r.get("html_url"), default_branch=r.get("default_branch"), description=r.get("description"),
            topics=[t.lower() for t in r.get("topics") or []], org=org, token=self.token,
        )
        info.archived = bool(r.get("archived"))
        info.fork = bool(r.get("fork"))
        if self.fetch_languages:
            info.languages = self.languages(r["full_name"])
        return info

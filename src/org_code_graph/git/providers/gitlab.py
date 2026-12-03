"""GitLab REST (v4) provider."""

from __future__ import annotations

from urllib.parse import quote

import httpx

from org_code_graph.git.providers.base import OrgInfo, Provider, RepoInfo

DEFAULT_BASE = "https://gitlab.com"


class GitLabProvider(Provider):
    name = "gitlab"

    def __init__(self, token: str | None = None, base_url: str | None = None,
                 client: httpx.Client | None = None, fetch_languages: bool = True):
        self.token = token
        self.base_url = (base_url or DEFAULT_BASE).rstrip("/")
        self.api = f"{self.base_url}/api/v4"
        headers = {"User-Agent": "org-code-graph"}
        if token:
            headers["PRIVATE-TOKEN"] = token
        self.client = client or httpx.Client(headers=headers, timeout=30,
                                             transport=httpx.HTTPTransport(retries=2))
        if client is not None:
            self.client.headers.update(headers)
        self.fetch_languages = fetch_languages

    def _paginate(self, url: str, params: dict | None = None) -> list[dict]:
        items: list[dict] = []
        page: str | None = "1"
        while page:
            resp = self.client.get(url, params={"per_page": 100, **(params or {}), "page": page})
            resp.raise_for_status()
            items.extend(resp.json())
            page = resp.headers.get("x-next-page") or None
        return items

    def list_repos(self, owner: str, kind: str = "org") -> list[RepoInfo]:
        if kind == "org":
            raw = self._paginate(f"{self.api}/groups/{quote(owner, safe='')}/projects",
                                 {"include_subgroups": "true", "with_shared": "false"})
        else:
            raw = self._paginate(f"{self.api}/users/{quote(owner, safe='')}/projects")
        return [self._to_repo(p) for p in raw]

    def get_repo(self, full_name: str) -> RepoInfo:
        resp = self.client.get(f"{self.api}/projects/{quote(full_name, safe='')}")
        resp.raise_for_status()
        return self._to_repo(resp.json())

    def languages(self, project_id: int | str) -> list[dict]:
        resp = self.client.get(f"{self.api}/projects/{project_id}/languages")
        resp.raise_for_status()
        # GitLab already returns percentages
        return sorted(({"name": k, "percentage": round(float(v), 2)} for k, v in resp.json().items()),
                      key=lambda l: -l["percentage"])

    def _to_repo(self, p: dict) -> RepoInfo:
        ns = p.get("namespace") or {}
        ns_path = ns.get("full_path") or p["path_with_namespace"].rsplit("/", 1)[0]
        org = OrgInfo(id=f"gitlab:{ns_path}", name=ns.get("name") or ns_path, provider="gitlab")
        info = RepoInfo(
            id=f"gitlab:{p['path_with_namespace']}", name=p.get("path") or p["name"],
            full_name=p["path_with_namespace"], clone_url=p["http_url_to_repo"], provider="gitlab",
            url=p.get("web_url"), default_branch=p.get("default_branch"), description=p.get("description"),
            topics=[t.lower() for t in (p.get("topics") or p.get("tag_list") or [])], org=org,
            token=self.token,
        )
        info.archived = bool(p.get("archived"))
        info.fork = "forked_from_project" in p
        if self.fetch_languages:
            info.languages = self.languages(p["id"])
        return info

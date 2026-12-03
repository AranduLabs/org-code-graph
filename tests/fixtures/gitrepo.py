"""Build throwaway multi-branch git repositories for tests."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path


class TempRepo:
    def __init__(self, path: Path, default_branch: str = "main"):
        self.path = path
        path.mkdir(parents=True, exist_ok=True)
        self._git("init", "-q", "-b", default_branch)
        self._git("config", "commit.gpgsign", "false")

    def _git(self, *args: str, author: str = "Dev", email: str = "dev@example.com") -> str:
        env = {**os.environ, "GIT_AUTHOR_NAME": author, "GIT_AUTHOR_EMAIL": email,
               "GIT_COMMITTER_NAME": author, "GIT_COMMITTER_EMAIL": email}
        return subprocess.run(["git", "-C", str(self.path), *args], check=True, capture_output=True,
                              text=True, env=env).stdout

    def checkout(self, branch: str, create: bool = False) -> None:
        self._git("checkout", "-q", *(["-b"] if create else []), branch)

    def commit(self, files: dict[str, str | None], message: str = "change", author: str = "Dev",
               email: str | None = None) -> str:
        for rel, content in files.items():
            target = self.path / rel
            if content is None:
                self._git("rm", "-q", rel)
                continue
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(content)
            self._git("add", rel)
        self._git("commit", "-q", "-m", message, author=author,
                  email=email or f"{author.lower()}@example.com")
        return self._git("rev-parse", "HEAD").strip()

    def delete_branch(self, branch: str) -> None:
        self._git("branch", "-q", "-D", branch)

    @property
    def url(self) -> str:
        return str(self.path)

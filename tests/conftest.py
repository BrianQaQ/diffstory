"""Shared fixtures for spinning up deterministic temporary Git repositories."""

from __future__ import annotations

import subprocess
from collections.abc import Callable
from pathlib import Path

import pytest


class TempGitRepo:
    """Helper wrapping a real temporary Git repository for integration and E2E tests."""

    def __init__(self, root: Path) -> None:
        self.root = root
        self._git("init", "-b", "main")
        self._git("config", "user.email", "test@diffstory.dev")
        self._git("config", "user.name", "DiffStory Test")

    def _git(self, *args: str) -> str:
        proc = subprocess.run(
            ["git", *args],
            cwd=str(self.root),
            capture_output=True,
            text=True,
            check=True,
        )
        return proc.stdout

    def write(self, rel_path: str, content: str) -> Path:
        full = self.root / rel_path
        full.parent.mkdir(parents=True, exist_ok=True)
        full.write_text(content, encoding="utf-8")
        return full

    def delete(self, rel_path: str) -> None:
        (self.root / rel_path).unlink()

    def commit_all(self, message: str) -> str:
        self._git("add", "-A")
        self._git("commit", "-m", message)
        return self._git("rev-parse", "HEAD").strip()

    def checkout_new(self, branch: str) -> None:
        self._git("checkout", "-b", branch)

    def stage(self, rel_path: str) -> None:
        self._git("add", rel_path)


@pytest.fixture
def make_git_repo(tmp_path: Path) -> Callable[[str], TempGitRepo]:
    def _factory(name: str = "sample-repo") -> TempGitRepo:
        repo_dir = tmp_path / name
        repo_dir.mkdir(parents=True, exist_ok=True)
        return TempGitRepo(repo_dir)

    return _factory

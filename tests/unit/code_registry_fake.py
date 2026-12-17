"""A code registry of made-up entries for a unit test: the real resolver and
`repo_scope.shown_reference` read it."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest

from server.code.domain.index.remote import repo_tag
from server.code.domain.index.repos import RegistryUnread


def entry(namespace: str, repo: str, git_remote: str, *, org: str = "acme") -> Any:
    """One configured entry: a trunk code namespace of `repo`, fetched from `git_remote`."""
    return SimpleNamespace(
        org=org, namespace=namespace, repo=repo, git_remote=git_remote, git_branch="main"
    )


def repo_id(configured: Any) -> str:
    """The id the registry derives for `configured`."""
    return repo_tag(configured.git_remote or configured.repo).removeprefix("repo:")


def configure(monkeypatch: pytest.MonkeyPatch, *entries: Any) -> None:
    """The registry holds `entries`, and nothing else."""
    for module in ("server.code.domain.index.repos", "server.code.app.repo_scope"):
        monkeypatch.setattr(f"{module}.configured_repos", lambda: list(entries))


def unread(monkeypatch: pytest.MonkeyPatch) -> None:
    """The registry has not been read: every reader of the entries refuses."""

    def refuse() -> list[Any]:
        raise RegistryUnread("the self-service repository registry is not read yet; retry")

    for module in ("server.code.domain.index.repos", "server.code.app.repo_scope"):
        monkeypatch.setattr(f"{module}.configured_repos", refuse)

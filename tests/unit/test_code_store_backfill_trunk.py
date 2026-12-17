"""The upgrade backfill gives a repository's store the trunk the rest of the code knows
(`main` / `master`, then the newest release), not the alphabetically first index."""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any

import pytest

from server.code.app.index import repo_registry, store_sweep
from server.code.app.index.store_control.keeper import lifecycle
from server.code.domain.index import repos, stores
from server.core import org_registry

pytestmark = pytest.mark.asyncio

ORG = "o"


def _entry(ns: str, branch: str) -> Any:
    return repo_registry.row_to_config(
        {
            "org": ORG,
            "namespace": ns,
            "repo": "acme/widgets",
            "git_branch": branch,
            "row_kind": "page",
            "active": True,
        }
    )


class _Repo:
    def __init__(self, heads: dict[str, str]) -> None:
        self.heads = heads

    async def get_state(self, org: str, ns: str, key: str) -> str:
        return self.heads.get(ns, "") if key == "git_head" else ""


@pytest.fixture(autouse=True)
def _world(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    async def read_stores() -> bool:
        return True

    monkeypatch.setattr(repo_registry, "read_stores", read_stores)
    monkeypatch.setattr(org_registry, "takes_work", lambda org, refused=None: True)
    stores.set_store_rows([])
    yield
    stores.reset_for_tests()
    repos.reset_for_tests()


async def _converted(
    monkeypatch: pytest.MonkeyPatch, entries: list[Any], heads: dict[str, str]
) -> list[str]:
    repos.set_registry_repos(entries, frozenset())
    seen: list[str] = []

    async def convert_to_store(org: str, src: Any, *, join_policy: str = "") -> str:
        seen.append(src.namespace)
        return "crs-" + "a" * 24

    monkeypatch.setattr(lifecycle, "convert_to_store", convert_to_store)
    await store_sweep.backfill_repositories(repo=_Repo(heads))
    return seen


async def test_the_store_takes_the_trunk_not_the_alphabetically_first_index(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`code-w-26-1` sorts before `code-w-main`; the trunk is `main`."""
    heads = {"code-w-26-1": "a" * 40, "code-w-main": "b" * 40}
    entries = [_entry("code-w-26-1", "26.1"), _entry("code-w-main", "main")]
    assert await _converted(monkeypatch, entries, heads) == ["code-w-main"]


async def test_without_a_trunk_index_the_newest_release_is_the_source(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    heads = {"code-w-26-2": "a" * 40, "code-w-26-10": "b" * 40, "code-w-26-9": "c" * 40}
    entries = [_entry(f"code-w-{b.replace('.', '-')}", b) for b in ("26.2", "26.10", "26.9")]
    assert await _converted(monkeypatch, entries, heads) == ["code-w-26-10"]


async def test_the_trunk_is_chosen_among_the_indexed_branches_only(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A trunk entry that has no index yet is not a source: the next in order is."""
    heads = {"code-w-26-1": "a" * 40, "code-w-26-2": "b" * 40}
    entries = [
        _entry("code-w-main", "main"),
        _entry("code-w-26-1", "26.1"),
        _entry("code-w-26-2", "26.2"),
    ]
    assert await _converted(monkeypatch, entries, heads) == ["code-w-26-2"]

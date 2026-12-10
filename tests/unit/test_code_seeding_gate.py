"""A namespace being built from a base is not readable until it is published
(`gates.refuse_unpublished`, `common.seeding`)."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest

from server.code.app import common
from server.core.errors import BackendUnavailableError
from server.transport import gates

pytestmark = pytest.mark.asyncio


class _Repo:
    def __init__(self, state: dict[str, Any]) -> None:
        self.state = state

    async def all_state(self, org: str, ns: str) -> dict[str, Any]:
        return self.state


def _world(monkeypatch: pytest.MonkeyPatch, state: dict[str, Any]) -> None:
    store = __import__("server.code.store.index", fromlist=["CodeRepo"])
    monkeypatch.setattr(store, "CodeRepo", lambda: _Repo(state))
    common._AS_OF_CACHE.pop(("o", "code-feat"))


def _op(name: str = "code.grep", *, read_only: bool = True) -> Any:
    return SimpleNamespace(name=name, read_only=read_only)


def _input(**kw: Any) -> Any:
    return SimpleNamespace(org="o", namespace="code-feat", namespaces=[], **kw)


async def test_a_namespace_between_its_copy_and_its_head_is_seeding(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _world(monkeypatch, {"seed_cursor": {"value": "heal"}})
    assert await common.seeding("o", "code-feat")


@pytest.mark.parametrize(
    "state",
    [
        {},
        {"seed_cursor": {"value": "choose"}},
        {"seed_cursor": {"value": "heal"}, "git_head": {"value": "a" * 40}},
    ],
)
async def test_a_namespace_with_no_rows_to_hold_back_is_not_seeding(
    monkeypatch: pytest.MonkeyPatch, state: dict[str, Any]
) -> None:
    _world(monkeypatch, state)
    assert not await common.seeding("o", "code-feat")


async def test_a_read_of_a_seeding_namespace_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    _world(monkeypatch, {"seed_cursor": {"value": "copy"}})
    with pytest.raises(BackendUnavailableError):
        await gates.refuse_unpublished(_op(), _input())


async def test_every_namespace_of_a_fan_out_is_checked(monkeypatch: pytest.MonkeyPatch) -> None:
    _world(monkeypatch, {"seed_cursor": {"value": "copy"}})
    inp = SimpleNamespace(org="o", namespace="", namespaces=["code-main", "code-feat"])
    with pytest.raises(BackendUnavailableError):
        await gates.refuse_unpublished(_op("code.search"), inp)


async def test_the_status_ops_and_writes_still_answer(monkeypatch: pytest.MonkeyPatch) -> None:
    _world(monkeypatch, {"seed_cursor": {"value": "copy"}})
    await gates.refuse_unpublished(_op("code.index_status"), _input())
    await gates.refuse_unpublished(_op("code.refresh", read_only=False), _input())
    await gates.refuse_unpublished(_op("memory.search"), _input())


async def test_a_published_namespace_is_read(monkeypatch: pytest.MonkeyPatch) -> None:
    _world(monkeypatch, {"seed_cursor": {"value": ""}, "git_head": {"value": "a" * 40}})
    await gates.refuse_unpublished(_op(), _input())

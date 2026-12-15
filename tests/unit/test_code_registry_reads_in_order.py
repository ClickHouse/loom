"""Two registry refreshes of one process install and acknowledge in the order they ran.

A refresh that read a store's key before a switch can return after one that read it
after: installed last, it would put the earlier mapping back and report its revision after
the newer one was acknowledged, and an unpin would drop own rows a process still reads. The
reads (and the installs and reports that follow them) run one at a time.
"""

from __future__ import annotations

import asyncio
from collections.abc import Iterator
from typing import Any

import pytest

from server.code.app.index import repo_registry as reg
from server.code.domain.index import stores
from server.code.store.index import CodeRepo
from server.code.store.index.store_control import StoreKey
from server.settings import settings

ORG, NS, STORE = "o", "code-b", "crs-" + "a" * 24


def _keys(version: int, pinned: int) -> list[StoreKey]:
    member = {
        "repository": STORE,
        "store": "" if pinned else STORE,
        "pinned": pinned,
        "active": True,
    }
    body = {
        "org": ORG,
        "repository": {"namespace": STORE, "active": True},
        "members": {NS: member},
    }
    return [StoreKey("code_store/k", version, "g", "w", body)]


@pytest.fixture
def reported(monkeypatch: pytest.MonkeyPatch) -> Iterator[list[int]]:
    out: list[int] = []

    async def report(ch: Any, reads: Any) -> None:
        out.append(reads["code_store/k"])

    monkeypatch.setattr(reg, "_report_registry_reads", report)
    monkeypatch.setattr(settings, "code_self_service_enabled", False)
    stores.set_store_rows([])
    yield out
    stores.set_store_rows([])


async def _two_refreshes(monkeypatch: pytest.MonkeyPatch, first: Any, second: Any) -> None:
    """`first` starts, is inside its read when `second` starts and finishes last."""
    gate = asyncio.Event()
    calls = 0

    async def rows(self: Any) -> list[StoreKey]:
        nonlocal calls
        calls += 1
        if calls == 1:
            await gate.wait()
            return _keys(1, pinned=0)  # read before the switch
        return _keys(2, pinned=1)  # read after it

    monkeypatch.setattr(CodeRepo, "store_keys", rows)
    a = asyncio.create_task(first())
    await asyncio.sleep(0.01)
    b = asyncio.create_task(second())
    await asyncio.sleep(0.01)
    gate.set()
    await asyncio.gather(a, b)


async def test_a_refresh_that_read_before_the_switch_does_not_replace_a_later_one(
    monkeypatch: pytest.MonkeyPatch, reported: list[int]
) -> None:
    await _two_refreshes(monkeypatch, reg.read_registry, reg.read_registry)
    member = stores.member(ORG, NS)
    assert stores.registry_reads() == {"code_store/k": 2} and member is not None and member.pinned
    assert reported == sorted(reported) and reported[-1] == 2, "the report never goes back"


async def test_a_standalone_store_read_is_ordered_with_a_full_refresh(
    monkeypatch: pytest.MonkeyPatch, reported: list[int]
) -> None:
    await _two_refreshes(monkeypatch, reg.read_registry, reg.read_stores)
    assert stores.registry_reads() == {"code_store/k": 2}
    assert reported == sorted(reported)

"""How a process reads the registries a member's read path comes from.

`read_registry` reads the store keys and `loom.code_repos` with sequential consistency: a
lagging replica must not pair a store registry from before a toggle with rows from after it
(or the other way), and a process reports a registry version only for what it has read. A
test that resets the registry resets the version this process last reported with it.
"""

from __future__ import annotations

import asyncio
from collections.abc import Iterator
from typing import Any

import pytest

from server.code.app.index import repo_registry
from server.code.app.index.store_control.keeper import snapshot
from server.code.store.index import CodeRepo
from server.core import ch as ch_core
from server.settings import settings


@pytest.fixture(autouse=True)
def _fresh() -> Iterator[None]:
    repo_registry.reset_for_tests()
    yield
    repo_registry.reset_for_tests()


async def test_the_registries_are_read_with_sequential_consistency(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen: dict[str, bool] = {}

    async def store_rows(self: Any) -> list[dict[str, Any]]:
        seen["store_keys"] = ch_core.sequential_reads_active()
        return []

    async def repo_rows(self: Any) -> list[dict[str, Any]]:
        seen["code_repos"] = ch_core.sequential_reads_active()
        return []

    async def no_report(_ch: Any, _reads: Any) -> None:
        return None

    monkeypatch.setattr(settings, "code_self_service_enabled", True)
    monkeypatch.setattr(CodeRepo, "store_keys", store_rows)
    monkeypatch.setattr(CodeRepo, "registry_rows", repo_rows)
    monkeypatch.setattr(repo_registry, "_report_registry_reads", no_report)

    assert await repo_registry.read_registry()
    assert seen == {"store_keys": True, "code_repos": True}
    assert not ch_core.sequential_reads_active(), "the mode ends with the read"


def test_resetting_the_registry_forgets_the_version_this_process_reported() -> None:
    snapshot._REPORTED = ("instance", (("code_store/x", 41),))
    repo_registry.reset_for_tests()
    assert snapshot._REPORTED is None


async def test_a_task_started_inside_a_read_waits_for_the_read_to_finish() -> None:
    """The read lock is held by the task that took it. A task created inside the lock
    copies the context, so a flag in it would pass the child through as the holder's own
    read; the child must wait for the holder to release, and the holder's own nested read
    still takes no second lock."""
    order: list[str] = []
    child_started = asyncio.Event()

    async def child() -> None:
        child_started.set()
        async with snapshot.one_read_at_a_time():
            order.append("child")

    async with snapshot.one_read_at_a_time():
        task = asyncio.create_task(child())
        await child_started.wait()
        await asyncio.sleep(0.05)
        async with snapshot.one_read_at_a_time():  # the holder's own nested read
            order.append("nested")
        order.append("holder")
    await asyncio.wait_for(task, 5)
    assert order == ["nested", "holder", "child"]

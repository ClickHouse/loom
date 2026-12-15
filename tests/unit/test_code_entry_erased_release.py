"""An ingest pass lets go of a store member whose erasure has begun, between two units of its
work, and the erasure's purge waits for the unit in flight and not for the whole pass.

A pass holds the entry lease of every store member it serves until it ends, and on a store
of several large members that is longer than the erasure's retry budget: `code.repo.remove`
of one member failed twice at its purge ("an ingest pass ... holds the entry lock") while the
pass worked through its siblings. The pass starts no work on an erased member
(`erasing.being_erased`), so keeping its lease buys nothing.
"""

from __future__ import annotations

import contextlib
from collections.abc import AsyncIterator, Iterator
from types import SimpleNamespace
from typing import Any

import pytest

from server.code.app.index import entry_lock, erasing, ingest_pass
from server.code.app.index.pass_budget import CodeIngestResult
from server.code.app.index.store_control.keeper import fence as entry_fence
from server.core import leases

ORG = "o"
events: list[str] = []


class _Lease:
    def __init__(self, name: str) -> None:
        self.name = name

    @contextlib.asynccontextmanager
    async def renewed(self) -> AsyncIterator[None]:
        try:
            yield
        finally:
            events.append(f"release:{self.name}")


@pytest.fixture(autouse=True)
def _fakes(monkeypatch: pytest.MonkeyPatch) -> Iterator[set[str]]:
    events.clear()
    erased: set[str] = set()

    async def take_lease(org: str, namespace: str, **_k: Any) -> _Lease:
        return _Lease(namespace)

    async def being_erased(org: str, namespace: str) -> bool:
        return namespace in erased

    monkeypatch.setattr(entry_lock, "take_lease", take_lease)
    monkeypatch.setattr(erasing, "being_erased", being_erased)
    monkeypatch.setattr(entry_fence, "_ERASED_CHECK_S", 0.0)
    yield erased


async def test_an_erased_member_the_pass_is_not_writing_gives_up_its_lease(
    _fakes: set[str],
) -> None:
    erased = _fakes
    async with entry_fence.pass_holds() as holds:
        for ns in ("a", "b", "c"):
            assert await holds.take(ORG, ns)
        erased.update({"b", "c"})
        assert await holds.release_erased(busy={(ORG, "c")}) == ["b"], "c is being written"
        assert events == ["release:b"]
        assert ("o", "b") in holds.departed and ("o", "c") not in holds.departed
        assert not entry_lock.fenced_here(ORG, "b") and entry_lock.fenced_here(ORG, "a")
    assert sorted(events) == ["release:a", "release:b", "release:c"], "the rest at the pass end"


async def test_a_removal_during_a_multi_member_pass_is_free_before_the_pass_ends(
    monkeypatch: pytest.MonkeyPatch, _fakes: set[str]
) -> None:
    """The pass works through three members; the erasure of the second begins while the
    first is being served. The second is skipped and its lease released before the third
    is served: the purge waits for one unit, not for the pass."""
    erased = _fakes
    ran: list[str] = []

    async def run_repo(cfg: Any, result: Any, budget: Any) -> None:
        ran.append(cfg.namespace)
        events.append(f"run:{cfg.namespace}")
        if cfg.namespace == "a":
            erased.add("b")  # the removal is recorded while a is served
        return None

    async def off(org: str) -> bool:
        return False

    monkeypatch.setattr(ingest_pass, "_run_repo", run_repo)
    monkeypatch.setattr(ingest_pass.customer, "switched_off", off)
    cfgs = [SimpleNamespace(org=ORG, namespace=ns, label=ns) for ns in ("a", "b", "c")]
    budget = SimpleNamespace(exhausted=lambda: False, seconds=60.0)
    async with entry_fence.pass_holds() as holds:
        for c in cfgs:
            assert await holds.take(ORG, c.namespace)
        await ingest_pass._commit_phase(cfgs, CodeIngestResult(), budget, budget)  # type: ignore[arg-type]
        assert events == ["run:a", "release:b", "run:c"]
    assert ran == ["a", "c"], "the pass resumes with the member after the erased one"


async def test_the_purge_waits_for_a_lease_that_is_released_within_the_bound(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.settings import settings

    asked = iter([True, True, False])
    slept: list[float] = []

    async def has_live_holder(name: str) -> bool:
        return next(asked)

    async def sleep(s: float) -> None:
        slept.append(s)

    monkeypatch.setattr(leases, "has_live_holder", has_live_holder)
    monkeypatch.setattr(erasing.asyncio, "sleep", sleep)
    monkeypatch.setattr(settings, "code_store_lease_wait_seconds", 120.0)
    assert await erasing._entry_held("lease") is False
    assert len(slept) == 2


async def test_the_purge_gives_up_when_the_lease_stays_held_past_the_bound(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.settings import settings

    async def has_live_holder(name: str) -> bool:
        return True

    async def sleep(s: float) -> None:
        return None

    monkeypatch.setattr(leases, "has_live_holder", has_live_holder)
    monkeypatch.setattr(erasing.asyncio, "sleep", sleep)
    monkeypatch.setattr(settings, "code_store_lease_wait_seconds", 0.0)
    assert await erasing._entry_held("lease") is True


async def test_a_lane_that_claims_the_entry_while_the_erasure_is_read_keeps_its_lease(
    monkeypatch: pytest.MonkeyPatch, _fakes: set[str]
) -> None:
    """The ledger read suspends the lane that asks; another lane starts writing `b` meanwhile.
    The busy set is read again once the answer is in, so the lease `b`'s writer stands on
    is not released under it."""
    _fakes.add("b")
    busy: set[tuple[str, str]] = set()

    async def being_erased(org: str, namespace: str) -> bool:
        busy.add((ORG, "b"))  # a second lane claims b while the ledger is read
        return namespace in _fakes

    monkeypatch.setattr(erasing, "being_erased", being_erased)
    async with entry_fence.pass_holds() as holds:
        assert await holds.take(ORG, "a")
        assert await holds.take(ORG, "b")
        assert await holds.release_erased(busy=busy) == []
        assert (ORG, "b") not in holds.departed and entry_lock.fenced_here(ORG, "b")


async def test_a_busy_namespace_of_another_org_does_not_protect_the_entry(
    _fakes: set[str],
) -> None:
    """Two orgs may share a derived namespace name: the lane writing `x` of `o2` says
    nothing about `x` of `o1`."""
    _fakes.add("x")
    async with entry_fence.pass_holds() as holds:
        assert await holds.take("o1", "x")
        assert await holds.take("o2", "x")
        assert await holds.release_erased(busy={("o2", "x")}) == ["x"]
        assert ("o1", "x") in holds.departed and ("o2", "x") not in holds.departed

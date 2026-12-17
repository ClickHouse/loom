"""A task that already holds a member's entry lease takes no second one for a pass.

`loom code backfill --phase embed` holds the member's lease for the whole run
(`member_write`) and its embed pass opens `pass_holds` to take the leases of the members
whose rows it writes. The pass must see the entry its task holds as held: a second lease of
the same name is refused by the first, and the run would find the rows of its own member
held by another and leave them (`embed_recovery._held_by_another`)."""

from __future__ import annotations

import contextlib
from collections.abc import AsyncIterator, Iterator
from typing import Any

import pytest

from server.code.app.index import entry_lock
from server.code.app.index.store_control.keeper import fence as entry_fence
from server.code.domain.index import stores

STORE = "crs-" + "e" * 24
ORG = "o"


class _Lease:
    def __init__(self, name: str) -> None:
        self.name = name
        self.lost = False

    @contextlib.asynccontextmanager
    async def renewed(self) -> AsyncIterator[None]:
        yield


@pytest.fixture
def taken(monkeypatch: pytest.MonkeyPatch) -> Iterator[list[tuple[str, str]]]:
    """The entries whose lease the fake lease store has given out: it refuses a name twice."""
    held: list[tuple[str, str]] = []

    async def take_lease(org: str, namespace: str, **_k: Any) -> _Lease:
        if (org, namespace) in held:
            raise entry_lock.EntryLockHeld(org, namespace, "lease")
        held.append((org, namespace))
        return _Lease(f"{org}/{namespace}")

    monkeypatch.setattr(entry_lock, "take_lease", take_lease)
    stores.set_store_rows(
        [{"org": ORG, "namespace": STORE, "row_kind": "repository", "active": True}]
        + [
            {
                "org": ORG,
                "namespace": ns,
                "row_kind": "member",
                "repository": STORE,
                "store": "" if pinned else STORE,
                "pinned": pinned,
                "active": True,
            }
            for ns, pinned in (("pinned", 1), ("plain", 0))
        ]
    )
    yield held
    stores.set_store_rows([])


@pytest.mark.parametrize("member", ["pinned", "plain"])
async def test_a_pass_inside_a_member_write_does_not_take_the_entry_again(
    taken: list[tuple[str, str]], member: str
) -> None:
    async with entry_fence.member_write(ORG, member):
        async with entry_fence.pass_holds(inherit=True) as holds:
            assert await holds.take(ORG, member), "its own task holds it"
            assert entry_lock.fenced_here(ORG, member)
    assert taken == [(ORG, member)], "one lease, taken by the write"
    assert not entry_lock.fenced_entries()


async def test_a_pass_inside_a_member_write_keeps_that_entry_held_as_it_takes_another(
    taken: list[tuple[str, str]],
) -> None:
    async with entry_fence.member_write(ORG, "pinned"):
        async with entry_fence.pass_holds(inherit=True) as holds:
            assert await holds.take(ORG, "plain")
            assert entry_lock.fenced_here(ORG, "pinned")
            assert entry_lock.fenced_here(ORG, "plain")
        assert entry_lock.fenced_here(ORG, "pinned"), "the write's own hold outlives the pass"
        assert not entry_lock.fenced_here(ORG, "plain")


async def test_a_pass_that_does_not_inherit_is_a_second_holder_of_the_entry(
    taken: list[tuple[str, str]],
) -> None:
    """An ingest pass nested in a write of the same member is not that write's own."""
    async with entry_fence.member_write(ORG, "pinned"):
        async with entry_fence.pass_holds() as holds:
            assert not await holds.take(ORG, "pinned")


async def test_a_pass_alone_still_refuses_an_entry_another_holder_keeps(
    taken: list[tuple[str, str]],
) -> None:
    taken.append((ORG, "plain"))  # another process holds it
    async with entry_fence.pass_holds() as holds:
        assert not await holds.take(ORG, "plain")
        assert await holds.take(ORG, "pinned")

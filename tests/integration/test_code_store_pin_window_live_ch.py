"""A pin or an unpin never makes a branch unreadable.

A member's chunk reads answer from two registry snapshots a process keeps apart: the
repos registry's `store_member` flag and the store registry's membership. A pin or an
unpin writes both, and a process reads them at different moments, so a read can meet one
new and one old. These tests read the member at every step of the toggle (every write and
every registry read), in a process whose snapshots lag, and while a reader runs beside the
toggle: every answer is the member's answer from before, never INDEXING and never empty.
They also pin the two orders the switch depends on across processes: the flag is written
before the registry row, and a process reports a registry version only once its flag
snapshot covers it, so the own rows an unpin drops are not read by a process that still
maps the member as pinned.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable
from datetime import UTC, datetime
from typing import Any

import pytest

from server.code.app import store_members
from server.code.app.index import repo_registry
from server.code.app.index.repo_registry import row_to_config
from server.code.app.index.store_control.keeper import fleet as store_fleet
from server.code.app.index.store_control.keeper import membership, snapshot
from server.code.app.index.store_control.keeper import pin as store_pin
from server.code.domain.index import repos, stores
from server.code.store.index import CodeRepo, content_store
from server.core.errors import IndexingError
from server.settings import settings
from tests.integration import _store_fleet_fakes as fleet_fakes
from tests.integration import _store_world as sw
from tests.integration._resources import unique_org

pytestmark = pytest.mark.asyncio


def _mine(w: sw.World, pairs: list[tuple[str, str]]) -> list[tuple[str, str]]:
    """The entries of this test's org: another test's pending unpin is not this one's."""
    return [p for p in pairs if p[0] == w.org]


@pytest.fixture
async def world(ch_client: Any, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[sw.World]:
    async def eligible(_org: str, _ns: str) -> bool:
        return True

    monkeypatch.setattr(content_store, "member_eligible", eligible)
    monkeypatch.setattr(settings, "code_intel_enabled", True)
    monkeypatch.setattr(settings, "code_self_service_enabled", True)
    monkeypatch.setattr(settings, "code_store_intent_grace_seconds", 0)
    monkeypatch.setattr(store_fleet, "reached", fleet_fakes.reached(True))
    monkeypatch.setattr(store_fleet, "fleet_reads_stores", fleet_fakes.reads(True))
    w = await sw.build(unique_org("store-window"), 2)
    now = datetime.now(UTC).replace(microsecond=0, tzinfo=None)
    for ns in w.members:
        # The repos registry flags every unpinned member, as `add_branch` leaves it.
        await w.repo.insert_code_repo_row(
            {
                "org": w.org,
                "namespace": ns,
                "repo": "it/window",
                "git_remote": "https://github.com/it/window.git",
                "git_branch": ns,
                "row_kind": "page",
                "created_by": "member",
                "created_at": now,
                "updated_at": now,
                "store_member": 1,
            }
        )
    assert await repo_registry.read_registry()
    try:
        yield w
    finally:
        sw.reset()
        repos.reset_for_tests()


def _flag(w: sw.World, ns: str) -> bool | None:
    return repos.store_member_marker(w.org, ns)


class Watch:
    """Answers the member's three read ops at chosen moments and keeps what went wrong."""

    def __init__(self, w: sw.World, ns: str, monkeypatch: pytest.MonkeyPatch) -> None:
        self.w, self.ns, self.mp = w, ns, monkeypatch
        self.expected: dict[str, Any] = {}
        self.problems: list[str] = []
        self.order: list[str] = []

    async def start(self) -> None:
        self.expected = await sw.reads(self.w, self.ns, self.mp)
        sw.assert_serves(self.expected, self.ns)

    async def probe(self, where: str) -> None:
        try:
            store_members.refuse_store_member_read("code.search", self.w.org, self.ns)
            got = await sw.reads(self.w, self.ns, self.mp)
        except IndexingError:
            self.problems.append(f"{where}: INDEXING")
            return
        if got != self.expected:
            self.problems.append(f"{where}: answered differently")

    def around(self, target: Any, name: str) -> None:
        """Probe before and after every call of `target.name`, and record its order."""
        real: Callable[..., Awaitable[Any]] = getattr(target, name)

        async def wrapped(*args: Any, **kwargs: Any) -> Any:
            await self.probe(f"before {name}")
            out = await real(*args, **kwargs)
            self.order.append(name)
            await self.probe(f"after {name}")
            return out

        self.mp.setattr(target, name, wrapped)

    def around_toggle(self) -> None:
        for name in ("set_store_member_flag", "cas_store_key", "drop_own_chunk_rows"):
            self.around(self.w.repo, name)
        for name in ("read_stores", "read_registry"):
            self.around(repo_registry, name)


async def test_a_member_reads_at_every_step_of_a_pin(
    world: sw.World, monkeypatch: pytest.MonkeyPatch
) -> None:
    w = world
    member = w.members[0]
    watch = Watch(w, member, monkeypatch)
    await watch.start()
    assert _flag(w, member) is True
    watch.around_toggle()

    assert await store_pin.pin(w.org, member, repo=w.repo) == "pinned"
    await watch.probe("settled")

    assert watch.problems == []
    assert {"set_store_member_flag", "cas_store_key"} <= set(watch.order)
    # Across processes: a process that reads the flag set sees a member whose own rows
    # are whole, so the flag goes first and the registry row after it.
    assert watch.order.index("set_store_member_flag") < watch.order.index("cas_store_key")


async def test_a_member_reads_at_every_step_of_an_unpin(
    world: sw.World, monkeypatch: pytest.MonkeyPatch
) -> None:
    w = world
    member = w.members[0]
    watch = Watch(w, member, monkeypatch)
    await watch.start()
    assert await store_pin.pin(w.org, member, repo=w.repo) == "pinned"
    assert await repo_registry.read_registry()  # this process maps the pin whole
    assert _flag(w, member) is False and stores.is_pinned(w.org, member)
    watch.around_toggle()

    assert await store_pin.unpin(w.org, member, repo=w.repo) == "unpinned"
    await watch.probe("settled")

    assert watch.problems == []
    assert await sw.own_ids(w, member) == set()
    assert watch.order.index("set_store_member_flag") < watch.order.index("cas_store_key")
    assert watch.order.index("cas_store_key") < watch.order.index("drop_own_chunk_rows")


async def test_a_reader_beside_a_pin_and_an_unpin_never_meets_indexing(
    world: sw.World, monkeypatch: pytest.MonkeyPatch
) -> None:
    w = world
    member = w.members[0]
    watch = Watch(w, member, monkeypatch)
    await watch.start()
    running = True

    async def reader() -> int:
        n = 0
        while running:
            await watch.probe(f"read {n}")
            n += 1
        return n

    task = asyncio.create_task(reader())
    await asyncio.sleep(0)
    assert await store_pin.pin(w.org, member, repo=w.repo) == "pinned"
    await asyncio.sleep(1.0)  # the reader runs in the state the pin left, as a process would
    assert await store_pin.unpin(w.org, member, repo=w.repo) == "unpinned"
    await asyncio.sleep(1.0)
    running = False
    assert await task >= 3
    assert watch.problems == []


async def test_a_process_that_has_not_read_the_toggle_yet_still_reads_the_member(
    world: sw.World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Another process maps the member's flag from before the pin: the store registry says
    pinned, the repos registry still says shared. It reads the member's own rows."""
    w = world
    member = w.members[0]
    watch = Watch(w, member, monkeypatch)
    await watch.start()
    await store_pin.pin(w.org, member, repo=w.repo)

    configs = [
        row_to_config(
            {
                "org": w.org,
                "namespace": ns,
                "repo": "it/window",
                "git_branch": ns,
                "row_kind": "page",
                "active": True,
                "store_member": 1,
            }
        )
        for ns in w.members
    ]
    repos.set_registry_repos(configs, frozenset())
    assert _flag(w, member) is True and stores.is_pinned(w.org, member)
    await watch.probe("a flag older than the pin")
    assert watch.problems == []
    assert not (await content_store.chunk_source(w.org, member)).shared


async def test_a_registry_version_is_reported_with_the_flags_it_covers(
    world: sw.World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The own rows an unpin drops are dropped once every live process has reported the
    switch's version. A report made while the process still held the old flag would let
    the drop through under a process that reads plain."""
    w = world
    member = w.members[0]
    seen: list[tuple[int, bool | None, bool]] = []
    real = CodeRepo.report_store_reads

    async def report(self: CodeRepo, instance_id: str, reads: dict[str, int]) -> None:
        seen.append(
            (max(reads.values(), default=0), _flag(w, member), stores.is_pinned(w.org, member))
        )
        await real(self, instance_id, reads)

    monkeypatch.setattr(CodeRepo, "report_store_reads", report)
    monkeypatch.setattr(snapshot, "_REPORTED", None)
    await store_pin.pin(w.org, member, repo=w.repo)
    await store_pin.unpin(w.org, member, repo=w.repo)

    assert seen, "no registry version reported"
    assert all(flag is (not pinned) for _v, flag, pinned in seen)
    assert any(pinned for _v, _f, pinned in seen) and any(not pinned for _v, _f, pinned in seen)


async def test_a_withdrawn_pinned_member_reads_throughout(
    world: sw.World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The sweep's withdrawal of an ineligible pinned member drops its member rows only;
    it reads its own rows before, during and after."""
    w = world
    member = w.members[0]
    watch = Watch(w, member, monkeypatch)
    await watch.start()
    await store_pin.pin(w.org, member, repo=w.repo)
    await watch.probe("pinned")
    for name in ("drop_member_rows", "set_state"):
        watch.around(w.repo, name)

    await membership.withdraw_member(w.org, member, repo=w.repo)
    await watch.probe("withdrawn")

    assert watch.problems == []
    assert await sw.named_ids(w, member) == set()
    assert await sw.own_ids(w, member)


async def test_an_unpin_that_could_not_drop_finishes_without_a_second_call(
    world: sw.World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """While a process still maps the member as pinned the unpin answers `unpinning` and
    keeps the own rows. The registry refresher resumes it on its next tick, once the fleet
    has read the switch: no second `code.repo.pin` call."""
    w = world
    member = w.members[0]
    before = await sw.reads(w, member, monkeypatch)
    await store_pin.pin(w.org, member, repo=w.repo)

    monkeypatch.setattr(store_fleet, "reached", fleet_fakes.reached(False))
    # the unpin waits two refresh intervals for the fleet before it answers `unpinning`
    monkeypatch.setattr(settings, "code_repos_refresh_seconds", 0)
    assert await store_pin.unpin(w.org, member, repo=w.repo) == "unpinning"
    assert _mine(w, await store_pin.pending(w.repo)) == [(w.org, member)]
    # the fleet has not read it yet: the call finishes nothing and names what waits
    assert _mine(w, await store_pin.resume_pending(w.repo)) == [(w.org, member)]
    assert await sw.own_ids(w, member)

    monkeypatch.setattr(store_fleet, "reached", fleet_fakes.reached(True))
    monkeypatch.setattr(settings, "code_repos_refresh_seconds", 1)
    task = await repo_registry.start_refresher()
    try:
        for _ in range(100):
            if not _mine(w, await store_pin.pending(w.repo)):
                break
            await asyncio.sleep(0.1)
    finally:
        task.cancel()
    assert _mine(w, await store_pin.pending(w.repo)) == []
    assert await sw.own_ids(w, member) == set()
    assert await sw.reads(w, member, monkeypatch) == before

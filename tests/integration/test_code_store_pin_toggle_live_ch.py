"""`code.repo.pin`: a member is pinned after the fact and unpinned again.

A member answers the three read ops the same before and after each toggle. Pinning copies
the rows the member names into its own namespace and reads them plain; unpinning reads
the store again and drops the own rows once every live process maps the member as
unpinned. A member just unpinned is erased like any other.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from typing import Any

import pytest

from server.code.app.index import repo_registry, store_sweep
from server.code.app.index.retire import code_tables_keyed_by_namespace, refresh_code_views
from server.code.app.index.store_control.keeper import fleet as store_fleet
from server.code.app.index.store_control.keeper import membership
from server.code.app.index.store_control.keeper import pin as store_pin
from server.code.domain.index import stores
from server.code.store.index import content_store
from server.core.errors import ValidationError
from server.erasure.store import steps_memory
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
    monkeypatch.setattr(settings, "code_store_intent_grace_seconds", 0)
    # Every live process maps the registry as the last write left it, unless a test says not.
    monkeypatch.setattr(store_fleet, "reached", fleet_fakes.reached(True))
    monkeypatch.setattr(store_fleet, "fleet_reads_stores", fleet_fakes.reads(True))
    try:
        yield await sw.build(unique_org("store-pin"), 2)
    finally:
        sw.reset()


async def _stat_rows(w: sw.World, ns: str) -> int:
    total = 0
    for table in ("loom.code_term_freq", "loom.code_doc_stats"):
        row = await w.ch.query_one(
            f"SELECT count() AS n FROM {table} WHERE org = {{o:String}} AND namespace = {{n:String}}",
            {"o": w.org, "n": ns},
        )
        total += int((row or {}).get("n") or 0)
    return total


async def test_pin_then_unpin_answers_the_same_and_leaves_no_own_rows(
    world: sw.World, monkeypatch: pytest.MonkeyPatch
) -> None:
    w = world
    member, sibling = w.members
    before = await sw.reads(w, member, monkeypatch)
    sw.assert_serves(before, member)
    sibling_before = await sw.reads(w, sibling, monkeypatch)
    named = await sw.named_ids(w, member)
    assert await sw.own_ids(w, member) == set()
    assert (await content_store.chunk_source(w.org, member)).shared

    assert await store_pin.pin(w.org, member, repo=w.repo) == "pinned"
    # Pinned: plain reads over rows of its own, the rows it names, the same answers.
    assert stores.is_pinned(w.org, member)
    assert not (await content_store.chunk_source(w.org, member)).shared
    assert await sw.own_ids(w, member) == named
    assert await sw.named_ids(w, member) == named
    assert await sw.reads(w, member, monkeypatch) == before
    assert await sw.reads(w, sibling, monkeypatch) == sibling_before
    assert await store_pin.pin(w.org, member, repo=w.repo) == "pinned"

    assert await store_pin.unpin(w.org, member, repo=w.repo) == "unpinned"
    # Unpinned: through the store again, nothing of its own left, the same answers.
    assert not stores.is_pinned(w.org, member)
    assert (await content_store.chunk_source(w.org, member)).shared
    assert await sw.own_ids(w, member) == set()
    for table in ("loom.code_chunks_prefix",):
        row = await w.ch.query_one(
            f"SELECT count() AS n FROM {table} WHERE org = {{o:String}} AND namespace = {{n:String}}",
            {"o": w.org, "n": member},
        )
        assert int((row or {}).get("n") or 0) == 0
    assert await _stat_rows(w, member) == 0
    assert await sw.named_ids(w, member) == named
    assert await sw.reads(w, member, monkeypatch) == before
    assert await sw.reads(w, sibling, monkeypatch) == sibling_before
    assert await store_pin.unpin(w.org, member, repo=w.repo) == "unpinned"


async def test_unpin_keeps_the_own_rows_until_every_process_maps_the_member_unpinned(
    world: sw.World, monkeypatch: pytest.MonkeyPatch
) -> None:
    w = world
    member = w.members[0]
    before = await sw.reads(w, member, monkeypatch)
    await store_pin.pin(w.org, member, repo=w.repo)
    named = await sw.named_ids(w, member)

    monkeypatch.setattr(store_fleet, "reached", fleet_fakes.reached(False))
    # the unpin waits two refresh intervals for the fleet before it answers `unpinning`
    monkeypatch.setattr(settings, "code_repos_refresh_seconds", 0)
    assert await store_pin.unpin(w.org, member, repo=w.repo) == "unpinning"
    # A process that still maps the member as pinned reads the own rows: they stay.
    assert await sw.own_ids(w, member) == named
    assert await sw.reads(w, member, monkeypatch) == before
    with pytest.raises(Exception, match="being unpinned"):
        await store_pin.pin(w.org, member, repo=w.repo)
    assert _mine(w, await store_pin.pending(w.repo)) == [(w.org, member)]

    # The sweep finishes it once the fleet has read the switch (the call that switched it
    # still holds the member's lease, and lets go as it finishes).
    monkeypatch.setattr(store_fleet, "reached", fleet_fakes.reached(True))
    for _ in range(100):
        await store_sweep.sweep_all(repo=w.repo)
        if not _mine(w, await store_pin.pending(w.repo)):
            break
        await asyncio.sleep(0.2)
    assert await sw.own_ids(w, member) == set()
    assert _mine(w, await store_pin.pending(w.repo)) == []
    assert await sw.reads(w, member, monkeypatch) == before


async def test_a_member_just_unpinned_is_erased_clean(
    world: sw.World, monkeypatch: pytest.MonkeyPatch
) -> None:
    w = world
    member, sibling = w.members
    await store_pin.pin(w.org, member, repo=w.repo)
    await store_pin.unpin(w.org, member, repo=w.repo)
    sibling_before = await sw.reads(w, sibling, monkeypatch)

    await membership.succeed_trunk(w.org, member)
    await steps_memory.purge_code_index_by_namespace(
        w.org,
        member,
        code_tables=code_tables_keyed_by_namespace,
        refresh_views=refresh_code_views,
    )
    await membership.release_member(w.org, member)
    await membership.forget_member(w.org, member)
    await repo_registry.read_stores()

    assert await sw.named_ids(w, member) == set() and await sw.own_ids(w, member) == set()
    assert await sw.store_ids(w) == await sw.named_ids(w, sibling)
    assert await sw.reads(w, sibling, monkeypatch) == sibling_before


async def test_the_toggle_refuses_what_it_cannot_do_without_losing_content(
    world: sw.World, ch_client: Any
) -> None:
    w = world
    member = w.members[0]
    with pytest.raises(ValidationError, match="not a member"):
        await store_pin.pin(w.org, "code-nobody-x", repo=w.repo)
    await store_pin.pin(w.org, member, repo=w.repo)
    # Its member rows gone, its own rows are the only copy the member holds in step with
    # nothing: dropping them would drop content, so the unpin refuses.
    await w.repo.drop_member_rows(w.org, member)
    with pytest.raises(ValidationError) as refused:
        await store_pin.unpin(w.org, member, repo=w.repo)
    assert refused.value.to_detail()["code"] == "MEMBER_ROWS_STALE"
    assert stores.is_pinned(w.org, member)
    assert await sw.own_ids(w, member)


async def test_a_pinned_member_the_store_cannot_share_says_so_and_not_that_its_rows_are_stale(
    world: sw.World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A member an outside grant reaches is never published into its store, so its own rows
    are in step with no member row: the unpin names the grant, not a pass that cannot help."""
    w = world
    member = w.members[0]
    await store_pin.pin(w.org, member, repo=w.repo)
    await w.repo.drop_member_rows(w.org, member)  # what a member that never published holds

    async def ineligible(_org: str, _ns: str) -> bool:
        return False

    monkeypatch.setattr(content_store, "member_eligible", ineligible)
    with pytest.raises(ValidationError) as refused:
        await store_pin.unpin(w.org, member, repo=w.repo)
    detail = refused.value.to_detail()
    assert detail["code"] == "MEMBER_NOT_ELIGIBLE"
    assert "grant" in detail["message"] and "set_access" in detail["message"]
    assert stores.is_pinned(w.org, member) and await sw.own_ids(w, member)


async def test_the_op_pins_and_unpins_by_namespace(
    world: sw.World, monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.code.api.models_repos import CodeRepoPinInput
    from server.code.app.repo_pin import handle_code_repo_pin

    member = world.members[0]
    before = await sw.reads(world, member, monkeypatch)
    pinned = await handle_code_repo_pin(
        CodeRepoPinInput(org=world.org, namespace=member, pinned=True)
    )
    assert (pinned.pinned, pinned.settled) == (True, True) and stores.is_pinned(world.org, member)
    assert await sw.reads(world, member, monkeypatch) == before
    unpinned = await handle_code_repo_pin(
        CodeRepoPinInput(org=world.org, namespace=member, pinned=False)
    )
    assert (unpinned.pinned, unpinned.settled) == (False, True)
    assert not stores.is_pinned(world.org, member) and await sw.own_ids(world, member) == set()
    assert await sw.reads(world, member, monkeypatch) == before


async def test_pin_and_unpin_wait_for_a_fleet_that_reads_stores(
    world: sw.World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An unpinned member is read through the store, which a build below the stores
    migration cannot do: the unpin answers OVERLOADED, retry, and moves nothing. A pin
    copies rows that build serves, but it hands its entry lease on until every live process
    reports the switch's registry version, which that build never does: it answers
    OVERLOADED too, rather than hold the lease for as long as the build lives."""
    from server.core.errors import OverloadedError

    w = world
    member, sibling = w.members
    await store_pin.pin(w.org, member, repo=w.repo)
    before = await sw.reads(w, member, monkeypatch)
    monkeypatch.setattr(store_fleet, "fleet_reads_stores", fleet_fakes.reads(False))
    with pytest.raises(OverloadedError):
        await store_pin.unpin(w.org, member, repo=w.repo)
    assert stores.is_pinned(w.org, member) and await sw.own_ids(w, member)
    assert await store_pin.pending(w.repo) == []
    with pytest.raises(OverloadedError):
        await store_pin.pin(w.org, sibling, repo=w.repo)
    assert not stores.is_pinned(w.org, sibling)

    monkeypatch.setattr(store_fleet, "fleet_reads_stores", fleet_fakes.reads(True))
    assert await store_pin.pin(w.org, sibling, repo=w.repo) == "pinned"
    assert await store_pin.unpin(w.org, member, repo=w.repo) == "unpinned"
    assert await sw.reads(w, member, monkeypatch) == before

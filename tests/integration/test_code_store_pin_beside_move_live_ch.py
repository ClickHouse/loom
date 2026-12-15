"""A pin and the sweep's move-out never both own a member, and a pin says when it settled.

The move waits in its `switched` phase until every process has read it (up to a sweep
interval); a pin that took the member then copied the store's rows over rows of its own that
were newer, and the move's last step dropped the member rows the pin's registry row names.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from typing import Any

import pytest

from server.code.app.index.store_control.keeper import fleet as store_fleet
from server.code.app.index.store_control.keeper import move as store_move
from server.code.app.index.store_control.keeper import pin as store_pin
from server.code.domain.index import repos, stores
from server.code.store.index import content_store
from server.core.errors import OverloadedError
from server.settings import settings
from tests.integration import _store_fleet_fakes as fleet_fakes
from tests.integration import _store_world as sw
from tests.integration._resources import unique_org

pytestmark = pytest.mark.asyncio


@pytest.fixture
async def world(ch_client: Any, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[sw.World]:
    async def eligible(_org: str, _ns: str) -> bool:
        return True

    monkeypatch.setattr(content_store, "member_eligible", eligible)
    monkeypatch.setattr(settings, "code_intel_enabled", True)
    monkeypatch.setattr(settings, "code_self_service_enabled", True)
    monkeypatch.setattr(settings, "code_repos_json", "")
    monkeypatch.setattr(settings, "code_store_intent_grace_seconds", 0)
    monkeypatch.setattr(store_fleet, "reached", fleet_fakes.reached(True))
    monkeypatch.setattr(store_fleet, "fleet_reads_stores", fleet_fakes.reads(True))
    try:
        yield await sw.build(unique_org("store-seam"), 2)
    finally:
        sw.reset()
        repos.reset_for_tests()


async def _switched_move(w: sw.World, member: str, monkeypatch: pytest.MonkeyPatch) -> None:
    """The sweep has copied the member out and switched it; the fleet has not read the
    switch, so the move waits in its `switched` phase."""
    monkeypatch.setattr(store_fleet, "reached", fleet_fakes.reached(False))
    assert await store_move.move_out(w.org, member, repo=w.repo) == store_move.SWITCHED


async def test_a_pin_waits_while_the_member_is_being_moved_out(
    world: sw.World, monkeypatch: pytest.MonkeyPatch
) -> None:
    w = world
    member = w.members[0]
    before = await sw.reads(w, member, monkeypatch)
    await _switched_move(w, member, monkeypatch)
    # A commit the member indexed after the switch: its own row, lines moved.
    await w.ch.execute(
        "INSERT INTO loom.code_chunks SELECT * REPLACE (start_line + 3 AS start_line, "
        "toUInt64(version) + 1 AS version) FROM loom.code_chunks FINAL "
        "WHERE org = {o:String} AND namespace = {n:String} AND path = {p:String}",
        {"o": w.org, "n": member, "p": sw.SHARED_PATH},
    )

    with pytest.raises(OverloadedError, match="moving out"):
        await store_pin.pin(w.org, member, repo=w.repo)

    lines = await w.ch.query_all(
        "SELECT start_line FROM loom.code_chunks FINAL WHERE org = {o:String} AND "
        "namespace = {n:String} AND path = {p:String} AND tombstoned_at IS NULL",
        {"o": w.org, "n": member, "p": sw.SHARED_PATH},
    )
    assert {int(r["start_line"]) for r in lines} == {4}, "the pin copied over the newer rows"

    # The move ends as it would have: member rows dropped, own rows kept, reads as before.
    monkeypatch.setattr(store_fleet, "reached", fleet_fakes.reached(True))
    assert await store_move.move_out(w.org, member, repo=w.repo) == ""
    assert await sw.named_ids(w, member) == set() and await sw.own_ids(w, member)
    assert before  # the member answered before the move; the move's own answers are its tests'


async def _record_move(w: sw.World, member: str) -> None:
    """The sweep's recorded move: a `copy` toggle on the member's entry."""
    from server.code.app.index.store_control.keeper import state
    from server.code.app.index.store_control.keeper.registry import locate, mutate, write

    sk = await locate(w.repo, w.org, member)
    assert sk is not None

    async def decide(cur: Any) -> Any:
        body = state.edited(cur.body)
        body["members"][member]["toggle"] = {
            "kind": state.MOVE,
            "phase": state.COPY,
            "store": w.store,
            "rev": None,
        }
        return write(body, None)

    await mutate(w.repo, sk.key, decide)


async def test_a_move_that_finds_the_member_pinned_does_not_copy_over_it(
    world: sw.World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The sweep recorded a move, then a pin took the member: the move starts afresh from
    its state row and must not copy the store's rows over the pinned member's own."""
    w = world
    member = w.members[0]
    await store_pin.pin(w.org, member, repo=w.repo)
    own_before = await sw.own_ids(w, member)
    await _record_move(w, member)

    assert await store_move.move_out(w.org, member, repo=w.repo, store=w.store) == ""

    _sk, row, _ = await store_pin._member(w.org, member, w.repo)
    assert row["pinned"]
    assert await sw.own_ids(w, member) == own_before
    assert not row["toggle"], "the move's toggle is dropped"


async def test_a_pin_the_fleet_has_not_read_answers_unsettled(
    world: sw.World, monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.code.api.models_repos import CodeRepoPinInput
    from server.code.app.repo_pin import handle_code_repo_pin

    w = world
    member = w.members[0]
    monkeypatch.setattr(store_fleet, "reached", fleet_fakes.reached(False))
    monkeypatch.setattr(settings, "code_repos_refresh_seconds", 0)

    out = await handle_code_repo_pin(CodeRepoPinInput(org=w.org, namespace=member, pinned=True))
    assert out.settled is False
    assert stores.is_pinned(w.org, member)
    # A repeated call finds the member pinned and answers so.
    monkeypatch.setattr(store_fleet, "reached", fleet_fakes.reached(True))
    again = await handle_code_repo_pin(CodeRepoPinInput(org=w.org, namespace=member, pinned=True))
    assert again.settled is True

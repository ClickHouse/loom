"""What a revalidation pass applies (`server/knowledge/app/revalidation.py`): at most the
setting's count of copies checked longer ago than the age, oldest first, within the
upstream budget; a copy the upstream answered gone retired and the address a moved copy
left retired, by a pass that went through every copy alone; the cursor of a partial pass
kept before the first copy it reported; fewer copies after a stopped pass, so that a pass
the budget stops on a reported copy every turn still completes; a legal hold deferring the
retirement; and the status a source shows of it.

Run over the fake page reader and test-kind revalidator of
`tests/unit/test_revalidation_core.py`, with `source_sync.retire_confirmed` recording the
addresses it is asked to retire, except where a case runs the real one over a recording
delete.

A defect these fail on: a pass that hands more than the setting allows or a copy checked
within the age; a removal or move applied from a pass the revalidator or the budget
stopped, or not applied by a complete one; a cursor moved past a reported copy a pass did
not apply; a take that does not shrink after a stop or grow back after a complete pass,
so a reported copy holds the rotation for good; a held copy deleted, or deferred again by
each rotation; a retirement after the source was removed; a status block that counts what
the pass did not retire, or drops what a pass that then failed retired."""

from __future__ import annotations

import json
from collections.abc import Callable
from datetime import timedelta
from typing import Any

import pytest

from server.knowledge.api.models_sources import KnowledgeSourceSync
from server.knowledge.app import revalidation, source_sync
from server.knowledge.app.revalidation import Moved
from server.knowledge.domain import sources as domain
from server.knowledge.domain.removals import Decided
from server.knowledge.domain.revalidation import TAKE_MIN, iso
from server.settings import settings
from tests.unit.hold_deferral_fakes import Deletes, Records, held_on
from tests.unit.hold_deferral_fakes import records as records  # the fixture
from tests.unit.hold_deferral_fakes import sync as sync  # the fixture
from tests.unit.test_revalidation_core import (
    KIND,
    NOW,
    RATE,
    _entry,
    _handed,
    _pass,
    _phase,
    _registered,
    _source,
    _uri,
    _with_previous,
    _World,
)
from tests.unit.test_revalidation_core import world as world  # the fixture
from tests.unit.upstream_budget_fake import FakeBudgets

_RETIRE_CONFIRMED = source_sync.retire_confirmed  # before the fixture records it instead
OLD = NOW - timedelta(days=30)
BURST_S = RATE.burst / RATE.rps  # the test kind's budget fills its burst again in this time


def _copies(world: _World, n: int) -> None:
    for i in range(n):
        world.pages.add(i, written=OLD)


async def test_a_pass_hands_at_most_the_setting_oldest_checked_first(world: _World) -> None:
    # 2,500 copies written long ago. The previous rotation passed the first 1,800 ten days
    # ago and the last 700 two days ago: those 700 are not due.
    _copies(world, 2500)
    state = _with_previous(
        previous_rotation_started_at=iso(NOW - timedelta(days=11)),
        previous_rotation_ended_at=iso(NOW - timedelta(days=2)),
        previous_marks=[
            [_uri(1799), iso(NOW - timedelta(days=10))],
            [_uri(2499), iso(NOW - timedelta(days=2))],
        ],
    )
    rv = _registered(world)
    _, state = await _phase(state)
    assert _handed(rv) == [_uri(i) for i in range(1000)]
    world.at(NOW + timedelta(minutes=15))
    _, state = await _phase(state)
    # The rest of the copies due, in the previous rotation's order, then the pass stops
    # at the first copy checked within the age.
    assert _handed(rv) == [_uri(i) for i in range(1000, 1800)]
    entry = _entry(state)
    assert entry["after"] == _uri(1799) and entry["last"]["checked"] == 800
    world.at(NOW + timedelta(minutes=30))
    reads = len(world.pages.reads)
    await _phase(state)
    assert len(rv.handed) == 2  # nothing is due
    assert len(world.pages.reads) == reads + 1  # one page read finds that out


async def test_a_complete_pass_retires_a_gone_copy_and_the_address_a_moved_one_left(
    world: _World,
) -> None:
    _copies(world, 5)
    renamed = "https://docs.example.com/p/renamed"
    _registered(world, outcomes={"item-1": "gone", "item-3": Moved("item-3", renamed)})
    turn, state = await _phase()
    assert world.retired == [_uri(1), _uri(3)] and turn.removed == 2
    entry = _entry(state)
    assert entry["last"] == {
        "pass": "complete",
        "checked": 3,
        "changed": 0,
        "skipped": 0,
        "gone": 1,
        "moved": 1,
        "retired": 1,
        "relocated": 1,
        "held": 0,
    }
    # The rotation went past them to the source's last address.
    assert entry["previous_marks"][-1][0] == _uri(4) and entry["take"] == 0
    assert world.counter.added == {
        "checked": 3,
        "gone": 1,
        "moved": 1,
        "retired": 1,
        "relocated": 1,
    }


async def test_a_move_to_the_copys_own_address_and_an_unknown_id_retire_nothing(
    world: _World,
) -> None:
    _copies(world, 3)

    class Reports:
        kind = KIND

        def selects(self, copy: Any) -> bool:
            return True

        async def revalidate(self, src: Any, copies: Any, run: Any) -> Any:
            return revalidation.RevalidateResult(
                checked=1,
                gone=["item-9"],  # handed in no copy of this pass
                moved=[Moved("item-0", _uri(0))],
            )

    revalidation.register(Reports())
    _, state = await _phase()
    assert world.retired == []
    assert _entry(state)["last"]["pass"] == "complete"


@pytest.mark.parametrize("stop", ["rate_limited", "budget"])
async def test_a_partial_pass_applies_nothing_and_its_cursor_waits_before_the_first_report(
    world: _World, stop: str
) -> None:
    """The revalidator reports copy 3 gone and copy 5 moved, then stops after 10 copies:
    on the upstream's rate, or because the test kind's budget refuses its eleventh draw."""
    _copies(world, 20)
    outcomes = {"item-3": "gone", "item-5": Moved("item-5", "https://docs.example.com/p/r5")}
    if stop == "budget":
        rv = _registered(world, outcomes=outcomes, draws=True)
    else:
        rv = _registered(world, outcomes=outcomes, stop_after=10)
    turn, state = await _phase()
    assert len(rv.handed[0]) == 20
    entry = _entry(state)
    assert entry["last"]["pass"] == "partial"
    assert (entry["last"]["gone"], entry["last"]["moved"]) == (1, 1)
    assert (entry["last"]["retired"], entry["last"]["relocated"]) == (0, 0)
    assert world.retired == [] and turn.removed == 0
    assert entry["after"] == _uri(2)  # before the copy reported gone
    assert entry["take"] == TAKE_MIN  # a stop of either kind: what it reached, at the least
    # The next pass reads them again first, completes and applies both.
    rv.draws, rv.stop_after = False, None
    world.at(NOW + timedelta(minutes=15))
    _, state = await _phase(state)
    assert _handed(rv)[0] == _uri(3)
    assert world.retired == [_uri(3), _uri(5)]
    assert _entry(state)["last"]["pass"] == "complete"


async def test_a_budget_that_stops_each_pass_on_a_reported_copy_still_retires_it(
    world: _World, upstream_budgets: FakeBudgets
) -> None:
    """The budget lets each pass through 10 copies, fewer than the least take, and copy 3
    is gone. Fails when the take stays past what a pass gets through: every pass then
    stops on that copy, which no pass applies, and no copy after it is read again."""
    _copies(world, 40)
    rv = _registered(world, outcomes={"item-3": "gone"}, draws=True)
    _, state = await _phase()
    assert (_entry(state)["after"], _entry(state)["take"]) == (_uri(2), TAKE_MIN)
    # The burst again, and a pass that starts on the reported copy stops on it as well.
    upstream_budgets.advance(BURST_S)
    world.at(NOW + timedelta(minutes=15))
    _, state = await _phase(state)
    assert _handed(rv) == [_uri(i) for i in range(3, 40)] and world.retired == []
    assert (_entry(state)["after"], _entry(state)["take"]) == (_uri(2), 10)
    # It handed no more than that pass got through: it completes and retires the copy.
    upstream_budgets.advance(BURST_S)
    world.at(NOW + timedelta(minutes=30))
    _, state = await _phase(state)
    assert _handed(rv) == [_uri(i) for i in range(3, 13)] and world.retired == [_uri(3)]
    entry = _entry(state)
    assert (entry["last"]["pass"], entry["after"], entry["take"]) == (
        "complete",
        _uri(12),
        TAKE_MIN,
    )


async def test_a_pass_the_deadline_stops_hands_what_it_reached_and_grows_back(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "knowledge_revalidate_items_per_pass", 300)
    _copies(world, 800)
    rv = _registered(world, stop_after=120, stop_as="deadline")
    _, state = await _phase()
    entry = _entry(state)
    assert (entry["last"]["pass"], entry["take"], entry["after"]) == ("partial", 120, _uri(119))
    rv.stop_after = None
    _, state = await _phase(state)
    assert _handed(rv) == [_uri(i) for i in range(120, 240)]
    assert _entry(state)["take"] == 240
    _, state = await _phase(state)
    assert _handed(rv) == [_uri(i) for i in range(240, 480)]
    # Twice 240 passes the setting's 300: the setting's count again.
    assert _entry(state)["take"] == 0
    _, state = await _phase(state)
    assert _handed(rv) == [_uri(i) for i in range(480, 780)]


async def test_a_deadline_before_the_first_copy_shrinks_to_the_least(world: _World) -> None:
    _copies(world, 200)
    rv = _registered(world, stop_after=0, stop_as="deadline")
    _, state = await _phase()
    assert _entry(state)["take"] == 50
    rv.stop_after = None
    _, state = await _phase(state)
    assert _handed(rv) == [_uri(i) for i in range(50)]


def _deletes(monkeypatch: pytest.MonkeyPatch, then: Callable[[], None] = lambda: None) -> Deletes:
    """The source's real retirements (`retire_confirmed`) over a recording delete, which
    calls `then` after each one."""
    monkeypatch.setattr(source_sync, "retire_confirmed", _RETIRE_CONFIRMED)
    deletes = Deletes(set())

    async def delete(input: Any, *, review_route: str = "") -> Any:
        out = await deletes(input, review_route=review_route)
        then()
        return out

    monkeypatch.setattr(source_sync.writes, "handle_knowledge_delete", delete)
    return deletes


async def test_the_turns_bounds_stop_the_retirements_before_the_next_report(
    world: _World, sync: dict[str, Any], records: Records, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The first retirement spends the turn's document bound: the copy after it waits,
    and the cursor stays before it."""
    _copies(world, 6)
    _registered(world, outcomes={"item-1": "gone", "item-4": "gone"})
    run = _pass()
    deletes = _deletes(monkeypatch, then=lambda: setattr(run, "left", 0))
    _, state = await _phase(run=run)
    entry = _entry(state)
    assert deletes.deleted == [_uri(1)]
    assert (entry["after"], entry["last"]["pass"], entry["take"]) == (_uri(3), "partial", 50)
    assert (entry["last"]["retired"], entry["previous_rotation_ended_at"]) == (1, "")


async def test_a_copy_no_longer_the_sources_is_left_and_not_counted(
    world: _World, sync: dict[str, Any], records: Records, monkeypatch: pytest.MonkeyPatch
) -> None:
    _copies(world, 3)
    _registered(world, outcomes={"item-0": "gone", "item-2": "gone"})
    deletes = _deletes(monkeypatch)

    async def free(src: Any, uri: str) -> bool:
        return uri != _uri(2)  # another writer holds it now

    monkeypatch.setattr(source_sync, "_free", free)
    turn, state = await _phase()
    assert deletes.deleted == [_uri(0)] and turn.removed == 1
    entry = _entry(state)
    assert (entry["last"]["pass"], entry["last"]["retired"]) == ("complete", 1)
    assert world.counter.added["retired"] == 1


async def test_a_held_gone_copy_is_deferred_once_and_kept(
    world: _World,
    sync: dict[str, Any],
    records: Records,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _copies(world, 3)
    deletes = _deletes(monkeypatch)
    sync["held"] = held_on(_uri(1))
    _registered(world, outcomes={"item-1": "gone"})
    turn, state = await _phase()
    assert deletes.deleted == [] and (turn.removed, turn.deferred) == (0, 1)
    (call,) = records.deferrals
    assert call["docs"] == {_uri(1): (7,)} and call["cause"] == "store_retired"
    assert call["decided"] == Decided("lookup")
    # Counted as held, never as retired: the copy stays live.
    assert (_entry(state)["last"]["retired"], _entry(state)["last"]["held"]) == (0, 1)
    assert world.counter.added == {"checked": 2, "gone": 1, "held": 1}
    # A later rotation reads it again: its retirement already waits on the hold, so no
    # second record and audit row is written, and the pass neither retired nor held one.
    turn, state = await _phase()
    assert len(records.deferrals) == 1 and (turn.removed, turn.deferred) == (0, 0)
    assert (_entry(state)["last"]["retired"], _entry(state)["last"]["held"]) == (0, 0)


async def test_a_source_removed_during_the_rereads_retires_nothing(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    _copies(world, 3)
    _registered(world, outcomes={"item-1": "gone"})

    async def removed(src: Any) -> Any:
        raise source_sync.SourceGone("acme/handbook/policies")

    monkeypatch.setattr(source_sync, "require_current", removed)
    with pytest.raises(source_sync.SourceGone):
        await _phase()
    assert world.retired == []


async def test_a_failed_retirement_keeps_the_rotation_as_stored(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    _copies(world, 3)
    _registered(world, outcomes={"item-1": "gone"})

    async def down(*a: Any, **k: Any) -> None:
        raise ConnectionError("store down")

    monkeypatch.setattr(source_sync, "retire_confirmed", down)
    turn, state = await _phase()
    entry = _entry(state)
    assert (entry["last"]["pass"], entry["last"]["retired"]) == ("error", 0)
    assert "after" not in entry and turn.status == "ok"
    assert world.counter.added == {"error": 1, "checked": 2, "gone": 1}


async def test_a_retirement_failing_on_a_later_page_counts_the_earlier_ones(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a pass whose retirements fail part way records and counts none of the
    copies the earlier pages retired or deferred."""
    _copies(world, 4)
    moved = Moved("item-2", "https://docs.example.com/p/r2")
    _registered(world, outcomes={"item-0": "gone", "item-2": moved, "item-3": "gone"})

    async def fails_on_the_last(
        src: Any, uris: Any, run: Any, turn: Any, *, into: Any, out_of_time: Any
    ) -> None:
        into.retired.add(uris[0])
        into.deferred.add(uris[1])
        raise ConnectionError("store down")

    monkeypatch.setattr(source_sync, "retire_confirmed", fails_on_the_last)
    _, state = await _phase()
    entry = _entry(state)
    assert (entry["last"]["pass"], entry["last"]["retired"]) == ("error", 1)
    assert (entry["last"]["relocated"], entry["last"]["held"]) == (0, 1)
    assert "after" not in entry
    assert world.counter.added == {
        "error": 1,
        "checked": 1,
        "gone": 2,
        "moved": 1,
        "retired": 1,
        "held": 1,
    }


async def test_the_status_shows_the_rotation_and_what_the_last_pass_retired(
    world: _World,
) -> None:
    _copies(world, 4)
    moved = Moved("item-2", "https://docs.example.com/p/r2")
    _registered(world, outcomes={"item-0": "gone", "item-2": moved})
    _, state = await _phase()
    sync = KnowledgeSourceSync(**domain.sync_shown(_source(), state["detail"]))
    assert sync.revalidated is not None
    assert sync.revalidated.model_dump() == {
        "rotation_started_at": "",
        "previous_rotation_ended_at": iso(NOW),
        "last_pass": "complete",
        "last_checked": 4,
        "last_retired": 1,
        "last_moved": 1,
        "last_held": 0,
    }
    # Before the first pass, and for a state without the entry, there is no block.
    shown = domain.sync_shown(_source(), json.dumps({"status": "ok"}))
    assert KnowledgeSourceSync(**shown).revalidated is None

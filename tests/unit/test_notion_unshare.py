"""A page store source's unshare bound (`kind_options.unshare_bound_s`): the id pass that
retires a page unshared from the integration within it, over an in-memory page store
(`notion_fake`) and a clock the tests move; the smallest bound a source holds and the
refusal of a smaller one; the WARNING lines and the counter of a source past its bound;
and the gauge the alert reads, from ClickHouse and under Postgres."""

from __future__ import annotations

import asyncio
import dataclasses
import json
import logging
import re
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest

from server.auth import machines
from server.clients import notion
from server.code.app.index.pass_budget import PassBudget
from server.core.datetimes import iso_utc_ms
from server.knowledge.api.models_sources import KnowledgeSourceKindOptions
from server.knowledge.app import source_sync
from server.knowledge.app import sources as app
from server.knowledge.domain import kinds
from server.knowledge.domain.kinds import notion as kind
from server.knowledge.domain.kinds.notion import UnsharePass
from server.knowledge.domain.legal_holds import HoldsUnreadable
from server.knowledge.domain.sources import NOTION_UNSHARE_MIGRATION
from server.observability import metrics, otel_probes
from server.settings import settings
from tests.unit.notion_fake import Workspace, oid, under_page
from tests.unit.source_claims_fake import claims as claims  # the fixture
from tests.unit.test_knowledge_sources import _Store
from tests.unit.test_knowledge_sources import fake as fake  # the fixture
from tests.unit.test_notion_workspace_items import (
    PAGE,
    ROLLOUT,
    _added,
    _refusal,
    _rollout,
    _stored,
    _update,
)
from tests.unit.test_notion_workspace_items import store_answers as store_answers  # the fixture

ROOT = oid(1)
BOUND = 3600
TURN = timedelta(minutes=15)
# The refusal of a bound below what the sync turns hold, at the default settings.
TURNS_REFUSAL = (
    "unshare_bound_s: an id pass is due every half bound and runs in a sync turn, and a "
    "source's next turn can end 2,100 s after the last one starts "
    "(knowledge_source_sync_interval_seconds plus twice "
    "knowledge_source_sync_max_pass_seconds); set at least 4,200 s"
)


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> Workspace:
    """A workspace source with a one-hour bound holding its root and three child pages,
    every one written."""
    w = Workspace().install(monkeypatch)
    w.source()
    w.sources[0] = dataclasses.replace(w.sources[0], kind_options={"unshare_bound_s": BOUND})
    w.add_page(ROOT, title="Handbook")
    for n in range(2, 5):
        w.add_page(oid(n), under_page(ROOT))
    for _ in range(10):
        _run()
        if w.detail()["traversal"]["phase"] == "done":
            break
    assert w.written() == {ROOT, oid(2), oid(3), oid(4)}
    return w


def _run() -> source_sync.PassResult:
    return asyncio.run(source_sync.run_sync())


def _pass(w: Workspace) -> dict[str, Any]:
    return w.detail()["unshare"]


def _turns(w: Workspace, n: int) -> None:
    for _ in range(n):
        w.now += TURN
        _run()


def _add_pages(w: Workspace, numbers: range) -> None:
    """Pages under the root, written by a full turn and the traversal's turns after it."""
    for n in numbers:
        w.add_page(oid(n), under_page(ROOT))
    asyncio.run(source_sync.run_sync(full=True))
    for _ in range(20):
        if w.detail()["traversal"]["phase"] == "done":
            break
        _run()


def _lookups(w: Workspace) -> list[str]:
    return [p.removeprefix("/pages/") for p in w.paths("GET") if p.startswith("/pages/")]


def test_an_unshared_page_leaves_within_the_bound_decided_by_its_lookup(world: Workspace) -> None:
    gone = oid(3)
    old = world.uri(gone)
    t0 = world.now
    world.unshared.add(gone)
    served_until = None
    while world.now < t0 + timedelta(seconds=2 * BOUND):
        world.now += TURN
        _run()
        if gone in world.written():
            served_until = world.now
    # The first pass due after t0, half a bound after the last one started, retired it.
    assert served_until == t0 + TURN
    assert served_until < t0 + timedelta(seconds=BOUND)
    assert world.written() == {ROOT, oid(2), oid(4)}
    assert [(uri, d.mechanism) for uri, d in world.removals] == [(old, "lookup")]
    assert _pass(world)["step"] == "done"
    # It left the traversal's map of pages, so the next generation does not read it.
    assert gone not in world.detail()["child_pages"]
    world.ledger.clear()
    asyncio.run(source_sync.run_sync(full=True))
    for _ in range(10):
        if world.detail()["traversal"]["phase"] == "done":
            break
        _run()
    assert gone not in _lookups(world)


def test_the_bound_counts_from_the_start_of_the_last_pass(world: Workspace) -> None:
    # A pass whose lookup fails in its first turn ends in the next. A page it listed that is
    # unshared between the two is left to the next pass: that pass is due half a bound
    # after the last one started, and the bound counts from that start.
    t0 = world.now
    hidden, gone = oid(2), oid(4)
    world.unlisted.add(hidden)
    world.answers[f"/pages/{hidden}"] = httpx.Response(503)
    _turns(world, 2)
    began = world.now
    assert (_pass(world)["step"], _pass(world)["started_at"]) == ("lookup", iso_utc_ms(began))
    world.unshared.add(gone)
    del world.answers[f"/pages/{hidden}"]
    _turns(world, 1)
    held = _pass(world)
    assert (held["step"], held["covered_from"], held["done_at"]) == (
        "done",
        iso_utc_ms(began),
        iso_utc_ms(world.now),
    )
    assert held["due_by"] == iso_utc_ms(began + timedelta(seconds=BOUND))
    assert gone in world.written()
    _turns(world, 1)
    assert world.now == began + timedelta(seconds=BOUND // 2) == t0 + timedelta(minutes=60)
    assert gone not in world.written() and _pass(world)["missed"] == 0


def test_a_page_the_search_leaves_out_but_the_store_answers_is_kept(world: Workspace) -> None:
    hidden = oid(2)
    world.unlisted.add(hidden)
    world.ledger.clear()
    _turns(world, 2)
    assert _lookups(world) == [hidden]
    assert hidden in world.written() and world.removals == []
    assert _pass(world)["step"] == "done" and "missing" not in _pass(world)


def test_a_page_in_the_trash_or_archived_is_retired_by_its_lookup(world: Workspace) -> None:
    trashed, archived = oid(3), oid(4)
    world.pages[trashed]["in_trash"] = True
    world.pages[archived]["archived"] = True
    world.unlisted.update({trashed, archived})
    old = {world.uri(trashed), world.uri(archived)}
    _turns(world, 4)  # two passes, one lookup each: the cap of four pages
    assert world.written() == {ROOT, oid(2)}
    assert {(uri, d.mechanism) for uri, d in world.removals} == {(u, "lookup") for u in old}


def test_a_refused_lookup_keeps_the_page_and_decides_it(world: Workspace) -> None:
    hidden = oid(2)
    world.unlisted.add(hidden)
    world.answers[f"/pages/{hidden}"] = httpx.Response(403)
    world.ledger.clear()
    _turns(world, 2)
    assert _lookups(world) == [hidden]
    assert hidden in world.written() and world.removals == []
    assert _pass(world)["step"] == "done" and "missing" not in _pass(world)


def test_a_failed_lookup_retires_nothing_and_the_pass_asks_again(world: Workspace) -> None:
    gone = oid(4)
    world.unshared.add(gone)
    world.answers[f"/pages/{gone}"] = httpx.Response(503)
    _turns(world, 2)
    assert gone in world.written() and world.removals == []
    assert (_pass(world)["step"], _pass(world)["missing"]) == ("lookup", [gone])
    # Not done: the next turn asks again, whether or not half a bound has passed.
    del world.answers[f"/pages/{gone}"]
    world.ledger.clear()
    _turns(world, 1)
    assert _lookups(world) == [gone] and gone not in world.written()
    assert _pass(world)["step"] == "done"


def test_unread_document_heads_leave_every_lookup_to_the_next_turn(
    world: Workspace, monkeypatch: pytest.MonkeyPatch
) -> None:
    gone = oid(4)
    world.unshared.add(gone)
    real = source_sync.legal_holds.held_documents

    async def unread(*args: Any, **kw: Any) -> Any:
        raise HoldsUnreadable("down")

    monkeypatch.setattr(source_sync.legal_holds, "held_documents", unread)
    done_at = _pass(world)["done_at"]
    world.ledger.clear()
    _turns(world, 2)
    assert gone in world.written() and world.removals == [] and _lookups(world) == []
    # Not done: no lookup was decided.
    assert (_pass(world)["step"], _pass(world)["missing"]) == ("lookup", [gone])
    assert _pass(world)["done_at"] == done_at
    monkeypatch.setattr(source_sync.legal_holds, "held_documents", real)
    _turns(world, 1)
    assert _lookups(world) == [gone] and gone not in world.written()
    assert _pass(world)["step"] == "done"


def test_pages_past_the_lookup_cap_wait_their_turn_and_count_once_late(
    world: Workspace, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    missed: list[int] = []
    monkeypatch.setattr(metrics, "record_unshare_bound_missed", missed.append)
    caplog.set_level(logging.WARNING, logger="loom.knowledge.source_sync")
    t0 = world.now
    unshared = [oid(2), oid(3), oid(4)]
    world.unshared.update(unshared)
    retired_at: dict[str, datetime] = {}
    overdue_at: list[datetime] = []
    for _ in range(6):
        caplog.clear()
        _turns(world, 1)
        retired_at = {i: world.now for i in unshared if i not in world.written()} | retired_at
        if any("overdue" in r.getMessage() for r in caplog.records):
            overdue_at.append(world.now)
        if world.now == t0 + timedelta(minutes=60):
            # Three stored pages: a pass looks up one of them, and leaves the rest.
            assert (_pass(world)["deferred"], _pass(world)["deferred_since"]) == (
                1,
                iso_utc_ms(t0),
            )
            shown = kind.unshare_shown(world.detail(), BOUND, world.now)
            assert shown is not None and shown["deferred"] == 1
    # One a pass, every half bound, starting after the page the last pass reached.
    assert retired_at == {
        oid(2): t0 + timedelta(minutes=30),
        oid(3): t0 + timedelta(minutes=60),
        oid(4): t0 + timedelta(minutes=90),
    }
    # Waiting past the bound, counted from the pass before the first that left them while
    # no round of lookups has ended: overdue until the pass that leaves none, and its
    # retirement counted late.
    assert overdue_at == [t0 + timedelta(minutes=75)]
    assert missed == [1] and _pass(world)["missed"] == 1
    assert (_pass(world)["deferred"], _pass(world)["deferred_since"]) == (0, "")


def _overdue_each_turn(w: Workspace, turns: int) -> list[int]:
    found = []
    for _ in range(turns):
        _turns(w, 1)
        found.append(kind.unshare_overdue_s(UnsharePass.of(_pass(w)), BOUND, w.now))
    return found


def test_pages_the_search_keeps_leaving_out_past_the_cap_hold_the_bound_round_after_round(
    world: Workspace, monkeypatch: pytest.MonkeyPatch
) -> None:
    missed: list[int] = []
    monkeypatch.setattr(metrics, "record_unshare_bound_missed", missed.append)
    # Two stored pages the search leaves out, though the store answers them: a pass looks
    # up one of the four stored pages, so one waits after every pass.
    world.unlisted.update({oid(2), oid(3)})
    # Each pass ends a round of two that started a pass before it: the bound counts from
    # the end of that pass, never from the first that left one.
    assert _overdue_each_turn(world, 16) == [0] * 16
    assert _pass(world)["deferred"] == 1
    assert _pass(world)["deferred_since"] == iso_utc_ms(world.now - timedelta(minutes=30))
    # A page unshared now leaves within the bound and is not counted late.
    t0 = world.now
    world.unshared.add(oid(3))
    while oid(3) in world.written():
        _turns(world, 1)
    assert world.now - t0 <= timedelta(seconds=BOUND)
    assert missed == [] and _pass(world)["missed"] == 0


def test_a_source_whose_rounds_outlast_the_bound_is_overdue_until_the_next_round_ends(
    world: Workspace,
) -> None:
    # Three of the four stored pages left out of the search: a round of lookups takes three
    # passes, longer than the bound, so the source falls past it between the passes that
    # end a round and is back inside at each of them.
    world.unlisted.update({oid(2), oid(3), oid(4)})
    minutes = [s // 60 for s in _overdue_each_turn(world, 16)]
    assert minutes == [0, 0, 0, 0, 15, 0, 15, 30, 45, 0, 15, 30, 45, 0, 15, 30]


def test_pages_whose_retirement_waits_on_a_hold_take_no_lookup_after_their_first(
    world: Workspace, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Three of the four stored pages unshared under a legal hold: a pass looks up one of
    # them, and its retirement waits on the hold.
    held = [oid(2), oid(3), oid(4)]
    uris = {world.uri(i) for i in held}
    deferred: dict[str, str] = {}

    async def holds(org: str, ns: str, addresses: Any, **_: Any) -> dict[str, tuple[int, ...]]:
        return {uri: (1,) for uri in addresses if uri in uris}

    async def defer(org: str, ns: str, docs: Any, *, decided: Any, **_: Any) -> int:
        deferred.update(dict.fromkeys(docs, decided.mechanism))
        return len(docs)

    async def waiting(org: str, ns: str, **_: Any) -> set[str]:
        return set(deferred)

    monkeypatch.setattr(source_sync.legal_holds, "held_documents", holds)
    monkeypatch.setattr(source_sync.document_removals, "defer_restorable", defer)
    monkeypatch.setattr(source_sync.document_removals, "deferred_uris", waiting)
    world.unshared.update(held)
    world.ledger.clear()
    _turns(world, 2)
    assert deferred == {world.uri(oid(2)): "lookup"} and world.removals == []
    _turns(world, 4)
    assert _lookups(world) == held and deferred == dict.fromkeys(uris, "lookup")
    # Decided: no later pass asks for them, leaves them to the next or falls past the
    # bound for them, and the hold keeps their copies.
    world.ledger.clear()
    assert _overdue_each_turn(world, 8) == [0] * 8
    assert _lookups(world) == [] and _pass(world)["deferred"] == 0
    assert set(held) <= world.written() and world.removals == []


def test_a_page_the_store_keeps_failing_holds_back_no_other_page(
    world: Workspace, monkeypatch: pytest.MonkeyPatch
) -> None:
    missed: list[int] = []
    monkeypatch.setattr(metrics, "record_unshare_bound_missed", missed.append)
    t0 = world.now
    stuck, gone = oid(4), oid(2)
    world.unshared.add(stuck)
    world.answers[f"/pages/{stuck}"] = httpx.Response(503)
    _turns(world, 3)
    # Asked again by each turn of its pass until the next pass is due.
    assert (_pass(world)["step"], _pass(world)["missing"]) == ("lookup", [stuck])
    _turns(world, 1)
    left = _pass(world)
    # Then left to a later pass, the bound counting for it from the pass before.
    assert left["step"] == "done" and "missing" not in left
    assert left["failing"] == {stuck: iso_utc_ms(t0)}
    # A page unshared now has the next pass's lookup, and leaves within the bound.
    world.unshared.add(gone)
    unshared_at = world.now
    while gone in world.written():
        _turns(world, 1)
    assert world.now - unshared_at <= timedelta(seconds=BOUND)
    assert missed == [] and stuck in world.written()
    # The source is past its bound for the page it could not decide, which shows as left.
    assert kind.unshare_overdue_s(UnsharePass.of(_pass(world)), BOUND, world.now) == 900
    shown = kind.unshare_shown(world.detail(), BOUND, world.now)
    assert shown is not None and shown["deferred"] == 1
    # Once the store answers it, it is retired, counted late from its own time.
    del world.answers[f"/pages/{stuck}"]
    while stuck in world.written():
        _turns(world, 1)
    assert missed == [1] and "failing" not in _pass(world)
    assert kind.unshare_overdue_s(UnsharePass.of(_pass(world)), BOUND, world.now) == 0


def test_pages_the_store_keeps_failing_leave_the_turn_s_lookups_to_the_pages_not_yet_asked(
    world: Workspace, monkeypatch: pytest.MonkeyPatch
) -> None:
    _add_pages(world, range(10, 60))
    assert kind.lookup_cap(len(world.written())) == 3
    stuck, gone = [oid(10), oid(11)], oid(12)
    for i in stuck:
        world.unshared.add(i)
        world.answers[f"/pages/{i}"] = httpx.Response(503)
    world.unshared.add(gone)
    # A turn's documents take one lookup: fewer than the pages the store keeps failing.
    monkeypatch.setattr(settings, "knowledge_source_sync_documents_per_turn", 1)
    before = _pass(world)["started_at"]
    began = world.now + timedelta(seconds=BOUND // 2)
    while _pass(world).get("started_at") != iso_utc_ms(began):
        _turns(world, 1)
    # Each failed page goes behind the pages not yet asked.
    assert _pass(world)["missing"] == [stuck[1], gone, stuck[0]]
    _turns(world, 1)
    assert _pass(world)["missing"] == [gone, *stuck]
    _turns(world, 1)
    # The gone page had the third turn's lookup. Only failed pages are left once the next
    # pass is due: the pass leaves them, the bound counting for them from the pass before.
    assert world.now == began + timedelta(seconds=BOUND // 2)
    assert gone not in world.written() and set(stuck) <= world.written()
    left = _pass(world)
    assert left["step"] == "done" and "missing" not in left
    assert left["failing"] == dict.fromkeys(stuck, before)


def _old_copy(w: Workspace, page: str) -> str:
    """A second copy of `page`, at an address after its own: a moved page's old address
    stays stored until a full listing retires it."""
    uri = f"{w.uri(page)}-old"
    w.docs[uri] = {**w.docs[w.uri(page)]}
    return uri


def test_a_page_whose_lookup_fails_beside_a_copy_waiting_on_a_hold_is_left_failing(
    world: Workspace, monkeypatch: pytest.MonkeyPatch
) -> None:
    t0 = world.now
    page = oid(4)
    old = _old_copy(world, page)

    async def holds(org: str, ns: str, addresses: Any, **_: Any) -> dict[str, tuple[int, ...]]:
        return {uri: (1,) for uri in addresses if uri == old}

    async def waiting(org: str, ns: str, **_: Any) -> set[str]:
        return {old}

    # The old copy's retirement waits on a hold; the live copy's lookup fails.
    monkeypatch.setattr(source_sync.legal_holds, "held_documents", holds)
    monkeypatch.setattr(source_sync.document_removals, "deferred_uris", waiting)
    world.unshared.add(page)
    world.answers[f"/pages/{page}"] = httpx.Response(503)
    _turns(world, 3)
    assert (_pass(world)["step"], _pass(world)["missing"]) == ("lookup", [page])
    _turns(world, 1)
    left = _pass(world)
    assert left["step"] == "done" and left["failing"] == {page: iso_utc_ms(t0)}
    assert world.uri(page) in world.docs and world.removals == []


@pytest.mark.parametrize("split", ["documents", "time"])
def test_a_page_whose_copies_a_turn_splits_waits_for_its_last(
    world: Workspace, monkeypatch: pytest.MonkeyPatch, split: str
) -> None:
    page = oid(4)
    old = _old_copy(world, page)
    world.unshared.add(page)
    spent: list[str] = []
    if split == "documents":
        monkeypatch.setattr(settings, "knowledge_source_sync_documents_per_turn", 1)
    else:
        real = PassBudget.exhausted
        monkeypatch.setattr(PassBudget, "exhausted", lambda self: bool(spent) or real(self))

        def last_in_time(request: httpx.Request) -> httpx.Response:
            spent.append(page)
            return world._found(world.pages, page)

        world.answers[f"/pages/{page}"] = last_in_time
    world.ledger.clear()
    _turns(world, 2)
    # The turn's documents or its time ran out after the page's first copy: the page is
    # not decided.
    assert world.uri(page) not in world.docs and old in world.docs
    assert (_pass(world)["step"], _pass(world)["missing"]) == ("lookup", [page])
    spent.clear()
    world.answers.pop(f"/pages/{page}", None)
    _turns(world, 1)
    # The next turn of the same pass retires the other copy.
    assert old not in world.docs and _pass(world)["step"] == "done"
    assert _lookups(world) == [page, page]


def test_a_page_retired_late_from_two_addresses_counts_once(
    world: Workspace, monkeypatch: pytest.MonkeyPatch
) -> None:
    missed: list[int] = []
    monkeypatch.setattr(metrics, "record_unshare_bound_missed", missed.append)
    page = oid(4)
    old = _old_copy(world, page)
    world.unshared.add(page)
    world.now += timedelta(seconds=2 * BOUND)
    _run()
    assert page not in world.written() and old not in world.docs
    assert missed == [1] and _pass(world)["missed"] == 1


def test_a_rate_limit_mid_search_resumes_from_its_cursor_with_the_ids_kept(
    world: Workspace,
) -> None:
    _add_pages(world, range(10, 160))
    assert len(world.written()) == 154
    asked: list[str] = []
    limited: list[str] = []

    def second_page(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        if body["filter"]["value"] == "page":
            asked.append(str(body.get("start_cursor") or ""))
        if body.get("start_cursor") == "100" and not limited:
            limited.append("100")  # the first request of the second page alone
            return httpx.Response(429)
        return world._search(body)

    world.answers["/search"] = second_page
    # Pages the search lists that the source does not store are not kept.
    for n in range(300, 305):
        world.add_page(oid(n))
    world.now += timedelta(seconds=BOUND)
    _run()
    held = _pass(world)
    # The pass's own: the turn keeps what its reading of the changes completed.
    assert world.detail()["status"] == "ok"
    assert world.detail()["error"] == "unshare id pass: search page: rate_limited"
    assert (held["step"], held["cursor"]) == ("pages", "100")
    seen = world.detail()["unshare_seen"]
    assert len(seen) == 95 and set(seen) <= world.written()
    asked.clear()
    _run()
    # The turn's own reading of the changes starts at the first page; the pass goes on
    # from its cursor.
    assert asked == ["", "100"]
    assert _pass(world)["step"] == "done" and len(world.written()) == 154
    assert world.detail()["unshare_seen"] == {}
    # Every page the search returned is counted, stored or not, over both turns.
    assert (_pass(world)["listed"], _pass(world)["listing"]) == (159, 0)


def test_a_rate_limit_on_a_lookup_stops_the_pass_and_keeps_the_rest_to_look_up(
    world: Workspace,
) -> None:
    _add_pages(world, range(10, 36))
    assert len(world.written()) == 30 and kind.lookup_cap(30) == 2
    first, second = oid(10), oid(11)
    world.unshared.update({first, second})
    world.answers[f"/pages/{second}"] = httpx.Response(429)
    _turns(world, 2)
    assert world.detail()["status"] == "ok"
    assert world.detail()["error"].startswith("unshare id pass: ")
    assert first not in world.written() and second in world.written()
    assert (_pass(world)["step"], _pass(world)["missing"]) == ("lookup", [second])
    del world.answers[f"/pages/{second}"]
    _turns(world, 1)
    assert second not in world.written() and _pass(world)["step"] == "done"
    assert [d.mechanism for _, d in world.removals] == ["lookup", "lookup"]


def test_an_expired_search_cursor_restarts_the_listing_with_the_ids_kept(
    world: Workspace,
) -> None:
    _add_pages(world, range(10, 160))
    first = oid(159)  # the newest id: on the search's first page
    asked: list[str] = []
    expired: list[str] = []

    def expiring(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        if body["filter"]["value"] == "page":
            asked.append(str(body.get("start_cursor") or ""))
        if body.get("start_cursor") == "100" and not expired:
            # The cursor expired, and the listing that starts over leaves out a page the
            # first one returned.
            expired.append("100")
            world.unlisted.add(first)
            return httpx.Response(400, json={"object": "error", "code": "validation_error"})
        return world._search(body)

    world.answers["/search"] = expiring
    world.now += timedelta(seconds=BOUND)
    world.ledger.clear()
    _run()
    # The turn's own reading of the changes, then the pass's listing, which starts over.
    assert asked == ["", "", "100", "", "100"]
    held = _pass(world)
    assert held["step"] == "done" and world.detail()["status"] == "ok"
    # The ids the first listing returned are kept: the page it listed is not looked up.
    assert _lookups(world) == [] and first in world.written()
    # The listing that started over counts its own pages alone.
    assert (held["listed"], held["listing"]) == (153, 0)


def test_a_store_that_refuses_every_cursor_stops_the_pass_after_one_restart(
    world: Workspace,
) -> None:
    _add_pages(world, range(10, 160))
    asked: list[str] = []

    def refusing(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        if body["filter"]["value"] == "page":
            asked.append(str(body.get("start_cursor") or ""))
        if body.get("start_cursor"):
            return httpx.Response(400, json={"object": "error", "code": "validation_error"})
        return world._search(body)

    world.answers["/search"] = refusing
    world.now += timedelta(seconds=BOUND)
    world.ledger.clear()
    _run()
    # The turn's own reading, then the pass's listing, which starts over once and stops at
    # the second refusal: the turn keeps its time for the legs after the pass.
    assert asked == ["", "", "100", "", "100"]
    detail = world.detail()
    assert detail["status"] == "ok" and detail["error"].startswith("unshare id pass: ")
    assert (_pass(world)["step"], _lookups(world), world.removals) == ("pages", [], [])


def test_a_turn_that_stops_before_its_id_pass_still_measures_the_source(
    world: Workspace, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    async def closed(*args: Any, **kw: Any) -> str:
        return ""

    monkeypatch.setattr(app, "credential_for", closed)
    caplog.set_level(logging.WARNING, logger="loom.knowledge.source_sync")
    held = UnsharePass.of(_pass(world))
    since = held.since()
    assert since is not None
    # The bound as the turn reads it: doubled since the last turn stored it.
    world.sources[0] = dataclasses.replace(
        world.sources[0], kind_options={"unshare_bound_s": 2 * BOUND}
    )
    world.now = since + timedelta(seconds=2 * BOUND + 300)
    world.ledger.clear()
    _run()
    assert world.detail()["status"] == "credential_invalid" and world.ledger == []
    stored = _pass(world)
    assert (stored["step"], stored["covered_from"]) == ("done", held.covered_from)
    assert stored["due_by"] == iso_utc_ms(since + timedelta(seconds=2 * BOUND))
    assert [r.getMessage() for r in caplog.records if "overdue" in r.getMessage()] == [
        "unshare pass of acme/eng-acme/wiki overdue: 300 s past the bound"
    ]


def test_an_overdue_pass_and_a_late_retirement_each_log_the_source_never_a_page(
    world: Workspace, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    missed: list[int] = []
    monkeypatch.setattr(metrics, "record_unshare_bound_missed", missed.append)
    gone = oid(2)
    world.unshared.add(gone)
    world.answers["/search"] = httpx.Response(503)
    caplog.set_level(logging.INFO, logger="loom.knowledge.source_sync")
    _turns(world, 5)  # 75 minutes: past the bound with the pass stuck in its search
    overdue = [r.getMessage() for r in caplog.records if "overdue" in r.getMessage()]
    assert overdue and all("acme/eng-acme/wiki" in m for m in overdue)
    assert _pass(world)["due_by"]
    del world.answers["/search"]
    caplog.clear()
    _turns(world, 1)
    assert gone not in world.written() and missed == [1] and _pass(world)["missed"] == 1
    late = [
        r for r in caplog.records if r.levelno == logging.WARNING and "retired" in r.getMessage()
    ]
    assert [r.getMessage().split(" pages ")[0] for r in late] == [
        "unshare pass of acme/eng-acme/wiki retired 1"
    ]
    for record in caplog.records:
        assert gone not in record.getMessage() and gone.replace("-", "") not in record.getMessage()


def _database_source(
    monkeypatch: pytest.MonkeyPatch, count: int = 3
) -> tuple[Workspace, str, list[str]]:
    """A source of one database item whose one data source holds `count` rows, every one
    written: the store, the data source and the rows, in id order."""
    w = Workspace().install(monkeypatch)
    database, data_source = oid(1, "d"), oid(1, "5")
    w.source()
    w.sources[0] = dataclasses.replace(
        w.sources[0],
        items=[{"type": "database", "id": database}],
        kind_options={"unshare_bound_s": BOUND},
    )
    w.add_page(ROOT, title="Handbook")
    w.add_database(database, ROOT, [data_source])
    rows = [oid(n, "6") for n in range(1, count + 1)]
    for row in rows:
        w.add_row(row, data_source)
    _run()
    assert w.written() == set(rows)
    return w, data_source, rows


def _unstamped(w: Workspace) -> None:
    """The stored state without the stamps of a complete turn, so a turn that writes them
    shows."""
    held = {k: v for k, v in w.detail().items() if k not in ("full_listed_at", "last_complete_at")}
    w.states["wiki"]["detail"] = json.dumps(held)


def test_a_database_row_unshared_before_a_full_turn_is_looked_up_once_and_retired_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    w, data_source, rows = _database_source(monkeypatch)
    gone = rows[1]
    old = w.uri(gone)
    w.unshared.add(gone)
    w.ledger.clear()
    w.now += timedelta(seconds=BOUND // 2)
    asyncio.run(source_sync.run_sync(full=True))
    # A full listing, which no longer has the row; the id pass looked it up and retired
    # it, and the listing's retirement left it.
    assert [q.get("filter") for q in w.queries(data_source)] == [None]
    assert _lookups(w) == [gone]
    assert [(uri, d.mechanism) for uri, d in w.removals] == [(old, "lookup")]
    assert w.written() == {rows[0], rows[2]} and _pass(w)["step"] == "done"


def test_a_rate_limit_in_the_id_pass_leaves_a_full_turn_its_listing_and_retirement(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    w, _, rows = _database_source(monkeypatch)
    gone = rows[1]
    old = w.uri(gone)
    w.unshared.add(gone)
    w.answers["/search"] = httpx.Response(429)
    _unstamped(w)
    w.now += timedelta(seconds=BOUND // 2)
    asyncio.run(source_sync.run_sync(full=True))
    detail = w.detail()
    assert (detail["status"], detail["error"]) == (
        "ok",
        "unshare id pass: search page: rate_limited",
    )
    # The turn completed its full listing: its own retirement looked the row up and
    # retired it, and the listing and the turn are recorded complete.
    assert [(uri, d.mechanism) for uri, d in w.removals] == [(old, "listing")]
    assert detail["full_listed_at"] and detail["last_complete_at"]
    # The pass resumes at the next turn.
    assert (_pass(w)["step"], _pass(w)["cursor"]) == ("pages", "")


def test_the_time_running_out_in_the_lookups_stops_the_pass_alone(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    w, _, rows = _database_source(monkeypatch, 30)
    assert kind.lookup_cap(30) == 2
    first, second = rows[:2]
    # The search leaves both out, though the store and the data source have them.
    w.unlisted.update({first, second})
    spent: list[str] = []
    real = PassBudget.exhausted
    monkeypatch.setattr(PassBudget, "exhausted", lambda self: bool(spent) or real(self))

    def last_in_time(request: httpx.Request) -> httpx.Response:
        spent.append(first)
        return w._found(w.pages, first)

    w.answers[f"/pages/{first}"] = last_in_time
    _unstamped(w)
    w.now += timedelta(seconds=BOUND // 2)
    w.ledger.clear()
    asyncio.run(source_sync.run_sync(full=True))
    detail = w.detail()
    # The turn's listing and writes completed: it keeps its stamps, and nothing cut it.
    assert (detail["status"], detail.get("cut_reason", "")) == ("ok", "")
    assert detail["full_listed_at"] and detail["last_complete_at"]
    assert _lookups(w) == [first] and w.removals == []
    assert (_pass(w)["step"], _pass(w)["missing"]) == ("lookup", [second])
    spent.clear()
    del w.answers[f"/pages/{first}"]
    w.ledger.clear()
    _run()
    assert _lookups(w) == [second] and _pass(w)["step"] == "done"


@pytest.mark.parametrize("refused", ["search", "lookup"])
def test_a_refused_token_in_the_id_pass_ends_the_turn_and_retires_nothing(
    monkeypatch: pytest.MonkeyPatch, refused: str
) -> None:
    w, _, rows = _database_source(monkeypatch)
    gone = rows[1]
    old = w.uri(gone)
    w.unshared.add(gone)
    path = "/search" if refused == "search" else f"/pages/{gone}"
    w.answers[path] = httpx.Response(401)
    _unstamped(w)
    w.now += timedelta(seconds=BOUND // 2)
    asyncio.run(source_sync.run_sync(full=True))
    detail = w.detail()
    assert detail["status"] == "credential_invalid"
    # The full listing no longer has the row, and its retirement did not run.
    assert w.removals == [] and gone in w.written()
    assert "full_listed_at" not in detail and "last_complete_at" not in detail
    resumes = ("pages", []) if refused == "search" else ("lookup", [gone])
    assert (_pass(w)["step"], _pass(w).get("missing", [])) == resumes
    del w.answers[path]
    _run()
    assert [(uri, d.mechanism) for uri, d in w.removals] == [(old, "lookup")]
    assert _pass(w)["step"] == "done"


def test_the_smallest_bound_two_passes_fit_in_a_quarter_of_the_rate_and_the_turns(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert kind.unshare_min_bound(100_000, 0, 3.0) == 5340
    assert kind.unshare_min_bound(200_000, 0, 3.0) == 10_680
    assert kind.unshare_min_bound(100_000, 0, notion.DOCUMENTED.rps) == 5640
    # The search lists every page the integration shares: a source that stores 1,000 of
    # 500,000 lists them all and looks up 10, 5,010 requests a pass.
    assert kind.unshare_requests(1_000, 500_000) == 5010
    assert kind.unshare_min_bound(1_000, 500_000, 3.0) == 13_380
    # A listing shorter than the stored pages is counted as long as they are.
    assert kind.unshare_min_bound(100_000, 50_000, 3.0) == 5340
    # A pass due runs in the source's next sync turn, which can end the 900 s interval and
    # two 600 s sync passes after the turn before it started: the bound holds twice that.
    assert kind.unshare_turn_gap_s() == 2100
    assert kind.unshare_turn_floor_s() == kind.unshare_min_bound(50_000, 0, 3.0) == 4200
    assert kind.unshare_min_bound(0, 0, 3.0) == 4200
    monkeypatch.setattr(settings, "knowledge_source_sync_interval_seconds", 3600)
    assert kind.unshare_min_bound(100_000, 0, 3.0) == 9600
    assert kind.lookup_cap(0) == 0 and kind.lookup_cap(1) == 1 and kind.lookup_cap(1000) == 40


def test_a_stored_pass_reads_back_whatever_the_state_holds() -> None:
    assert UnsharePass.of(None) == UnsharePass()
    assert UnsharePass.of({"step": "elsewhere", "cursor": "7"}) == UnsharePass()
    odd = UnsharePass.of({"step": "lookup", "missing": ["a", 3, None], "pages": 2})
    assert (odd.step, odd.missing, odd.pages) == ("lookup", ["a"], 2)
    # A field of another type than the pass writes starts a fresh pass.
    assert UnsharePass.of({"step": "lookup", "pages": "x"}) == UnsharePass()
    left = UnsharePass.of({"failing": {"a": "2026-12-15T11:00:00+00:00", "b": 3}})
    assert left.failing == {"a": "2026-12-15T11:00:00+00:00"} and "a" in left.state()["failing"]
    assert "failing" not in UnsharePass().state()
    now = datetime(2026, 12, 15, 12, tzinfo=UTC)
    # Due half a bound after the last pass started, however long ago it ended.
    done = UnsharePass(
        covered_from=iso_utc_ms(now - timedelta(minutes=29)),
        done_at=iso_utc_ms(now - timedelta(minutes=5)),
    )
    assert not kind.unshare_due(done, BOUND, now)
    assert kind.unshare_due(done, BOUND, now + timedelta(minutes=1))
    assert kind.unshare_due(dataclasses.replace(done, step="pages"), BOUND, now)
    assert kind.unshare_overdue_s(done, BOUND, now + timedelta(minutes=32)) == 60
    # A page a pass left undecided counts from its own time, when that is earlier.
    failing = {"a": iso_utc_ms(now - timedelta(minutes=59))}
    left_one = dataclasses.replace(done, failing=failing)
    assert kind.unshare_overdue_s(left_one, BOUND, now + timedelta(minutes=2)) == 60


def test_the_option_takes_15_minutes_to_7_days_and_every_entry_answers_it() -> None:
    assert kinds.parse_kind_options("notion", {"unshare_bound_s": 7200}, prior={}) == {
        "unshare_bound_s": 7200
    }
    for refused in (899, 604_801, True, "7200", 7200.5):
        with pytest.raises(Exception, match="unshare_bound_s"):
            kinds.parse_kind_options("notion", {"unshare_bound_s": refused}, prior={})
    with pytest.raises(ValueError):
        KnowledgeSourceKindOptions(unshare_bound_s=899)
    src = Workspace().source()
    assert kinds.entry_options(src) == {"author_tags": None, "unshare_bound_s": 21_600}


@pytest.fixture
def fleet(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """The highest migration every live process runs."""
    state: dict[str, Any] = {"at": NOTION_UNSHARE_MIGRATION}

    async def _fleet_at(ch: Any, migration: int) -> bool:
        return migration <= state["at"]

    monkeypatch.setattr(machines, "fleet_at", _fleet_at)
    monkeypatch.setattr("server.core.ch.get_client", lambda: None)
    return state


def test_an_update_below_what_the_rate_budget_meets_is_refused_naming_the_smallest(
    fake: _Store, fleet: dict[str, Any], store_answers: list[str]
) -> None:
    asyncio.run(_added([{"type": "page", "id": PAGE}]))
    key = next(iter(fake.rows))
    fake.rows[key] = dataclasses.replace(
        fake.rows[key], rate_budget={"declared_rps": 3.0, "burst": 1}
    )
    # 100,000 pages in 100,500 copies: a moved page's held old copy counts with its page.
    fake.documents["wiki"], fake.items["wiki"] = 100_500, 100_000
    detail = _refusal(_update(kind_options={"unshare_bound_s": 4800}))
    assert (detail["code"], detail["reason"], detail["smallest_s"], detail["binds"]) == (
        "VALIDATION_FAILED",
        "cadence_unmeetable",
        5340,
        "rate",
    )
    assert detail["message"] == (
        "unshare_bound_s: two id passes a bound must list the 100,000 pages its integration "
        "shares within a quarter of its rate budget; set at least 5,340 s"
    )
    assert "unshare_bound_s" not in _stored(fake).kind_options
    asyncio.run(_update(kind_options={"unshare_bound_s": 5340}))
    assert _stored(fake).kind_options["unshare_bound_s"] == 5340
    # A small source holds no bound below what its sync turns hold, and is told so.
    fake.documents["wiki"] = fake.items["wiki"] = 40
    small = _refusal(_update(kind_options={"unshare_bound_s": 4140}))
    assert (small["smallest_s"], small["binds"], small["message"]) == (4200, "turns", TURNS_REFUSAL)
    # Unless its last id pass listed many more pages than it stores: each pass lists them.
    held = {"unshare": {"listed": 500_000}}
    fake.states["wiki"] = {"state_value": "", "detail": json.dumps(held)}
    listing = _refusal(_update(kind_options={"unshare_bound_s": 7200}))
    assert (listing["smallest_s"], listing["message"]) == (
        13_380,
        "unshare_bound_s: two id passes a bound must list the 500,000 pages its integration "
        "shares within a quarter of its rate budget; set at least 13,380 s",
    )
    fake.states.clear()
    # Before every process runs the build that holds the bound, the option is not set.
    fleet["at"] = NOTION_UNSHARE_MIGRATION - 1
    assert _rollout(_update(kind_options={"unshare_bound_s": 7200})) == ROLLOUT
    # A bound the source cannot hold is refused before the rollout, as on an add.
    assert _refusal(_update(kind_options={"unshare_bound_s": 900}))["reason"] == (
        "cadence_unmeetable"
    )
    assert _stored(fake).kind_options["unshare_bound_s"] == 5340


def test_an_add_below_what_the_sync_turns_hold_is_refused(
    fake: _Store, fleet: dict[str, Any], store_answers: list[str]
) -> None:
    page = [{"type": "page", "id": PAGE}]
    detail = _refusal(_added(page, kind_options={"unshare_bound_s": 900}))
    assert (detail["reason"], detail["smallest_s"], detail["binds"], detail["message"]) == (
        "cadence_unmeetable",
        4200,
        "turns",
        TURNS_REFUSAL,
    )
    assert not fake.rows
    # Before every process runs the build that holds the bound, no source is added with it.
    fleet["at"] = NOTION_UNSHARE_MIGRATION - 1
    assert _rollout(_added(page, kind_options={"unshare_bound_s": 4200})) == ROLLOUT
    assert _refusal(_added(page, kind_options={"unshare_bound_s": 900}))["reason"] == (
        "cadence_unmeetable"
    )
    assert not fake.rows
    fleet["at"] = NOTION_UNSHARE_MIGRATION
    asyncio.run(_added(page, kind_options={"unshare_bound_s": 4200}))
    assert _stored(fake).kind_options["unshare_bound_s"] == 4200


@pytest.mark.parametrize("option", [{"listing_cadence_s": 1800}, {"single_presenter_offer": False}])
def test_an_observed_source_s_option_is_refused_on_a_source_that_lists_no_presenter(
    fake: _Store, fleet: dict[str, Any], store_answers: list[str], option: dict[str, Any]
) -> None:
    """Fails when a shared source takes an observed source's listing cadence or
    single-presenter offer, which no pass of it would read."""
    page = [{"type": "page", "id": PAGE}]
    added = _refusal(_added(page, kind_options=option))
    assert (added["code"], added["reason"]) == ("BAD_CONFIG", "kind_options")
    assert "observed" in added["message"] and not fake.rows
    asyncio.run(_added(page))
    updated = _refusal(_update(kind_options=option))
    assert (updated["code"], updated["reason"]) == ("BAD_CONFIG", "kind_options")
    assert not set(option) & set(_stored(fake).kind_options)


def test_an_entry_shows_the_pass_against_the_bound(world: Workspace) -> None:
    # A pass that lists the search, in a turn that counts the pages it read before its writes.
    world.now += timedelta(seconds=BOUND // 2)
    _run()
    src = world.sources[0]
    state = world.states["wiki"]
    detail = json.loads(state["detail"])
    later = world.now + timedelta(minutes=12)
    shown = app._shown_sync(src, state, detail, later, details=True, excluded=())
    assert shown.unshare is not None
    assert (shown.unshare.bound_s, shown.unshare.pass_age_s, shown.unshare.pages) == (
        BOUND,
        720,
        4,
    )
    assert shown.unshare.smallest_bound_s == kind.unshare_turn_floor_s()
    assert (shown.unshare.listed, shown.unshare.binds) == (4, "turns")
    # A source whose rate budget needs more than the turns' floor says so.
    held = {**detail, "unshare": {**detail["unshare"], "smallest_bound_s": 9600}}
    rate = app._shown_sync(src, state, held, later, details=True, excluded=())
    assert rate.unshare is not None and rate.unshare.binds == "rate"
    other = dataclasses.replace(src, kind="gdrive", items=[])
    assert app._shown_sync(other, state, detail, later, details=True, excluded=()).unshare is None
    # A source this build does not serve shows no count of its copies.
    mirrored = dataclasses.replace(src, access="mirrored")
    assert (
        app._shown_sync(mirrored, state, detail, later, details=True, excluded=()).unshare is None
    )


def test_the_gauge_reads_the_furthest_source_past_its_bound(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = datetime(2026, 12, 15, 12, tzinfo=UTC)
    dues = ["2026-12-15T11:00:00.000Z", "2026-12-15T13:00:00.000Z", "", "not a time"]
    assert otel_probes._unshare_series(dues, now) == [(3600.0, {})]
    assert otel_probes._unshare_series(dues[1:], now) == [(0.0, {})]
    assert otel_probes._unshare_series(["", "2026-12-15T11:00:00"], now) == []

    class _Client:
        sql = ""

        def query(self, sql: str) -> Any:
            _Client.sql = sql
            return type("R", (), {"result_rows": [(d,) for d in dues[:2]]})()

    monkeypatch.setattr(otel_probes, "_probe_client", _Client)
    monkeypatch.setattr(otel_probes.settings, "knowledge_source_sync_enabled", True)
    assert otel_probes._probe_unshare(now) == {"unshare_overdue_s": [(3600.0, {})]}
    assert "source_kind = 'notion'" in _Client.sql
    monkeypatch.setattr(otel_probes.settings, "knowledge_source_sync_enabled", False)
    assert otel_probes._probe_unshare(now) == {"unshare_overdue_s": []}


def test_under_postgres_a_sync_pass_feeds_the_gauge(monkeypatch: pytest.MonkeyPatch) -> None:
    from server.core import pg, pg_cursors
    from server.knowledge.store import pg_sources
    from server.knowledge.workers import source_sync as sync_worker

    now = datetime(2026, 12, 15, 12, tzinfo=UTC)

    def _frozen() -> Any:
        raise AssertionError("a read of ClickHouse's frozen copy")

    async def _dues(consumer: str, *, limit: int) -> list[str]:
        return ["2026-12-15T11:30:00.000Z", "", "not a time"]

    async def _no_details(consumer: str, *, limit: int) -> list[str]:
        return []

    async def _copied(record: str) -> None:
        return None

    async def _sync(**_: Any) -> source_sync.PassResult:
        return source_sync.PassResult()

    monkeypatch.setattr(otel_probes.settings, "knowledge_source_sync_enabled", True)
    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(pg_cursors, "require_done", _copied)
    monkeypatch.setattr(pg_sources, "unshare_due_bys", _dues)
    monkeypatch.setattr(pg_sources, "slack_follow_details", _no_details)
    monkeypatch.setattr(sync_worker, "run_sync", _sync)
    monkeypatch.setattr(otel_probes, "_probe_client", _frozen)
    monkeypatch.setattr(otel_probes, "_unshare", None)
    monkeypatch.setattr(otel_probes, "_census_reads_here", lambda: False)
    probe = otel_probes._state_gauge_probes()["unshare_probe"]
    assert not probe.reads_here() and probe(now) is None
    assert asyncio.run(sync_worker.run_pass()) == source_sync.PassResult()
    assert probe.reads_here()
    assert probe(now) == {"unshare_overdue_s": [(1800.0, {})]}


def test_under_postgres_the_gauge_reads_the_time_as_the_sync_writer_spells_it() -> None:
    """Fails when the Postgres read, which takes `due_by` out of the stored text without
    parsing it, misses the time the writer stored beside an escape jsonb refuses."""
    from server.knowledge.store import pg_sources
    from server.knowledge.store import sources as store

    due = "2026-12-15T11:30:00.000Z"
    held = UnsharePass(covered_from=due, failing={oid(2): due}, due_by=due).state()
    written = store.state_row(oid(1), "", {"queue": ["a\x00b"], kind.UNSHARE: held}).detail
    assert [m.group(1) for m in re.finditer(pg_sources._DUE_BY, written)] == [due]

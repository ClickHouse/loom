"""A page store source's workspace turn over an in-memory page store (`notion_fake`): what
a generation lists, writes, keeps out and retires, how it resumes across turns within the
pass's budget, what a turn reads of the edits since its stamp, how it tries again what
failed on what may pass, and how its state reads back from either store."""

from __future__ import annotations

import asyncio
import json
import time
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest

from server.clients import notion
from server.code.app.index.pass_budget import PassBudget
from server.core.datetimes import iso_utc_ms
from server.knowledge.app import source_sync
from server.knowledge.app import source_sync_notion_workspace as walk
from server.knowledge.app import sources as source_ops
from server.knowledge.domain import failures
from server.knowledge.domain import source_passes as passes
from server.knowledge.domain.kinds import notion as kind
from server.knowledge.domain.sources import KnowledgeSource, home
from server.knowledge.store import sources as source_store
from server.settings import settings
from tests.unit.notion_fake import (
    EDITED,
    TOKEN,
    Workspace,
    oid,
    under_page,
)
from tests.unit.source_claims_fake import claims as claims  # the fixture

ROOT = oid(1)
OTHER = oid(2)
DB1, DB2 = oid(1, "d"), oid(2, "d")
DS1, DS2 = oid(1, "5"), oid(2, "5")
PERSON = oid(7, "e")
# The store's own state write, which the test world replaces.
_WRITE_STATE = source_store.write_state


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> Workspace:
    w = Workspace().install(monkeypatch)
    w.source()
    w.add_page(ROOT, title="Handbook")
    return w


def _run(**kw: Any) -> source_sync.PassResult:
    return asyncio.run(source_sync.run_sync(**kw))


def _traversal(w: Workspace) -> dict[str, Any]:
    return w.detail()["traversal"]


def _generation(w: Workspace, *, full: bool = False, turns: int = 60) -> int:
    """Turns until the generation the first one starts or goes on with is done: how many."""
    for n in range(1, turns + 1):
        _run(full=full and n == 1)
        if _traversal(w)["phase"] == "done":
            return n
    raise AssertionError("the generation never finished")


def _children(w: Workspace, n: int, *, under: str = ROOT, family: str = "2") -> list[str]:
    """`n` child pages under `under`, which only the traversal finds."""
    found = [oid(100 + i, family) for i in range(n)]
    for page_id in found:
        w.add_page(page_id, under_page(under))
    w.unlisted.update(found)
    return found


def _mechanisms(w: Workspace) -> dict[str, str]:
    return {uri: decided.mechanism for uri, decided in w.removals}


def _fail_once(w: Workspace, path: str) -> None:
    """The store answers the next request to `path` 503, and as it holds after that."""

    def fail(request: httpx.Request) -> httpx.Response:
        del w.answers[path]
        return httpx.Response(503)

    w.answers[path] = fail


@dataclass
class _Paced(PassBudget):
    """A pass budget spent once the page store answered `requests` requests in the pass."""

    ledger: list[Any] = field(default_factory=list)
    at: int = 0
    requests: int = 0

    def exhausted(self) -> bool:
        return len(self.ledger) - self.at >= self.requests


def _pace(w: Workspace, monkeypatch: pytest.MonkeyPatch, requests: int) -> None:
    """Each pass may send the page store `requests` requests."""

    def budget() -> PassBudget:
        now = time.monotonic()
        return _Paced(now, now + 600.0, w.ledger, len(w.ledger), requests)

    monkeypatch.setattr(source_sync, "_budget", budget)


def _set_detail(w: Workspace, **values: Any) -> None:
    """Set keys of the stored sync state's detail, as another writer would."""
    state = w.states["wiki"]
    w.states["wiki"] = {**state, "detail": json.dumps({**json.loads(state["detail"]), **values})}


def _forget(w: Workspace, page_id: str) -> None:
    """Drop a known page from the stored state, as if no generation had found it."""
    state = w.states["wiki"]
    detail = json.loads(state["detail"])
    detail["child_pages"].pop(page_id)
    w.states["wiki"] = {**state, "detail": json.dumps(detail)}


def test_a_generation_writes_every_child_page_and_every_row_of_a_child_database(
    world: Workspace,
) -> None:
    kids = _children(world, 250)
    world.add_database(DB1, kids[0], [DS1])
    rows = [oid(500 + i, "6") for i in range(3)]
    for row in rows:
        world.add_row(row, DS1)
    world.unlisted.update([DS1, *rows])
    turns = _generation(world)
    assert world.written() == {ROOT, *kids, *rows}
    assert turns > 1  # 254 pages at 40 a turn
    trav = _traversal(world)
    assert (trav["generation"], trav["phase"], trav["incomplete"]) == (1, "done", False)
    assert world.detail()["data_sources"] == {DS1: f"{kids[0]}|1"}
    assert world.detail()["child_pages"][kids[1]] == f"{ROOT}|1"
    assert world.detail()["queue"] == {}


def test_an_excluded_data_source_is_never_queried_and_its_stored_rows_retire_by_rule(
    world: Workspace,
) -> None:
    gone = oid(9)
    world.add_database(DB1, ROOT, [DS1])
    world.add_database(DB2, ROOT, [DS2])
    kept, dropped = oid(1, "6"), oid(2, "6")
    world.add_row(kept, DS1)
    world.add_row(dropped, DS2)
    world.add_page(gone, under_page(ROOT))
    _generation(world)
    assert world.written() == {ROOT, kept, dropped, gone}
    old_row, old_page = world.uri(dropped), world.uri(gone)

    world.source([{"type": "exclude_data_source", "id": DS2}])
    world.unshared.add(gone)
    later = oid(3, "6")
    world.add_row(later, DS2)  # the search lists it
    world.ledger.clear()
    _generation(world, full=True)
    assert world.queries(DS2) == []
    assert f"/pages/{later}" not in world.paths("GET")  # the search says it is a row of DS2
    assert world.written() == {ROOT, kept}
    assert _mechanisms(world) == {old_row: "rule", old_page: "listing"}
    listing = next(d for uri, d in world.removals if uri == old_page)
    assert listing.listing_count >= 2 and len(listing.listing_digest) == 64
    assert set(world.detail()["data_sources"]) == {DS1}
    assert _traversal(world)["excluded"] >= 2


def test_an_excluded_creator_s_pages_and_those_under_them_are_not_written(
    world: Workspace,
) -> None:
    theirs, under, below = oid(3), oid(4), oid(5)
    world.add_page(theirs, under_page(ROOT), creator=PERSON)
    world.add_page(under, under_page(theirs))
    world.add_page(below, under_page(under))
    world.unlisted.add(under)  # the grandchild alone is listed by the search
    world.source([{"type": "exclude_creator", "id": PERSON}])
    _generation(world)
    assert world.written() == {ROOT}
    marks = world.detail()["child_pages"]
    assert marks[theirs] == f"{ROOT}|-1" and marks[below] == f"{under}|-1"
    counted = _traversal(world)["excluded"]
    world.now += timedelta(minutes=10)
    world.edit(theirs, iso_utc_ms(world.now - timedelta(minutes=5)))
    _run()
    assert _traversal(world)["excluded"] == counted
    assert world.written() == {ROOT}


def test_the_generation_records_a_page_an_excluded_creator_made_under_its_item(
    world: Workspace, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the turn that ends a generation records no page a creator exclusion kept
    out as `creator_excluded`, at the page's address and under the exclusion item's index,
    records the creator's id, or records a page kept out only because the page above it
    was."""
    from server.knowledge.app import source_unread

    rows: list[dict[str, Any]] = []

    async def fleet_at_cached(migration: int) -> bool:
        return True

    async def insert(found: list[dict[str, Any]]) -> None:
        rows.extend(found)

    monkeypatch.setattr(source_unread.instances, "fleet_at_cached", fleet_at_cached)
    monkeypatch.setattr(source_unread.store, "insert", insert)
    theirs, under = oid(3), oid(4)
    world.add_page(theirs, under_page(ROOT), creator=PERSON)
    world.add_page(under, under_page(theirs))
    world.source([{"type": "exclude_creator", "id": PERSON}])
    assert _generation(world) == 1
    recorded = world.detail()["unread"]
    assert recorded["shared"]["counts"] == {"creator_excluded": 1}
    assert [(r["reason"], r["rule_id"], r["address"]) for r in rows] == [
        ("creator_excluded", "creator:1", world.uri(theirs))
    ]
    assert PERSON not in json.dumps(recorded) + json.dumps(rows, default=str)


def test_a_page_whose_place_is_past_the_hop_bound_is_kept_unwritten_and_counted(
    world: Workspace,
) -> None:
    chain = [oid(n, "3") for n in range(40)]
    world.add_page(chain[0])
    for parent, page_id in zip(chain, chain[1:], strict=False):
        world.add_page(page_id, under_page(parent))
    world.unlisted.update(chain[:-1])  # the search lists the deepest page alone
    _generation(world)
    assert chain[-1] not in world.written()
    assert _traversal(world)["ancestry_unknown"] == 1
    assert world.detail()["child_pages"][chain[-1]] == f"{chain[-2]}|k1"


def test_a_page_read_before_its_parents_is_written_once_they_are(world: Workspace) -> None:
    chain = [oid(n, "3") for n in range(40)]
    edited = datetime.fromisoformat(EDITED)
    world.add_page(chain[0], edited=EDITED)
    for depth, (parent, page_id) in enumerate(zip(chain, chain[1:], strict=False), start=1):
        # Older the deeper: the search lists the deepest last, so the queue hands it out first.
        world.add_page(
            page_id, under_page(parent), edited=iso_utc_ms(edited - timedelta(minutes=depth))
        )
    _generation(world)
    assert set(chain) <= world.written()
    # The pages with more than 32 parents were kept once each, until their parent was read.
    assert _traversal(world)["ancestry_unknown"] == 7


def test_a_parent_whose_lookup_fails_once_keeps_none_of_its_children_out(
    world: Workspace,
) -> None:
    parent, second, first = oid(3), oid(4), oid(5)
    edited = datetime.fromisoformat(EDITED)
    world.add_page(parent, edited=EDITED)
    # Older first: the queue hands out the first child, then the second, then the parent.
    world.add_page(second, under_page(parent), edited=iso_utc_ms(edited - timedelta(minutes=1)))
    world.add_page(first, under_page(parent), edited=iso_utc_ms(edited - timedelta(minutes=2)))
    _fail_once(world, f"/pages/{parent}")
    _generation(world)
    assert {parent, first, second} <= world.written()
    assert world.detail()["child_pages"][first] == f"{parent}|1"


def test_an_edit_after_the_stamp_is_written_by_the_next_turn(world: Workspace) -> None:
    world.add_database(DB1, ROOT, [DS1])
    row, other = oid(1, "6"), oid(2, "6")
    world.add_row(row, DS1)
    world.add_row(other, DS1)
    _generation(world)
    world.now += timedelta(minutes=10)
    edited = iso_utc_ms(world.now - timedelta(minutes=5))
    world.edit(ROOT, edited, "Edited page.")
    world.edit(row, edited, "Edited row.")
    world.ledger.clear()
    _run()
    assert "Edited page." in world.docs[world.uri(ROOT)]["input"].content
    assert "Edited row." in world.docs[world.uri(row)]["input"].content
    # The search lists an edited row as a page: no data source is queried, and only the
    # edited pages are read.
    assert world.queries(DS1) == []
    assert world.paths("GET").count(f"/pages/{other}") == 0
    assert (world.block_reads(ROOT), world.block_reads(row)) == (1, 1)
    assert _traversal(world)["generation"] == 1  # no new generation for an edit
    assert world.detail()["changes"] == {
        "since": edited,
        "cursor": "",
        "newest": "",
        "incomplete": False,
    }
    assert world.states["wiki"]["state_value"] == edited


def test_edits_past_a_pass_s_budget_are_read_over_passes_each_once(
    world: Workspace, monkeypatch: pytest.MonkeyPatch
) -> None:
    kids = _children(world, 60)
    _generation(world)
    world.now += timedelta(minutes=10)
    start = world.now - timedelta(minutes=5)
    for i, page_id in enumerate(kids):
        world.edit(page_id, iso_utc_ms(start + timedelta(seconds=i)), f"Edit {i}.")
    world.unlisted.difference_update(kids)  # the search lists an edit
    world.ledger.clear()
    _pace(world, monkeypatch, 30)  # about 14 pages read a pass
    newest, passes = iso_utc_ms(start + timedelta(seconds=59)), 0
    while world.detail()["changes"]["since"] != newest:
        assert passes < 10, "the edits were never all read"
        _run()
        passes += 1
    assert passes > 1
    contents = [world.docs[world.uri(k)]["input"].content for k in kids]
    assert all(text.startswith(f"Edit {i}.") for i, text in enumerate(contents))
    # A page read in an earlier pass of the round costs no read when the search lists it
    # again: only the page a pass's budget ran out at is read twice.
    reads = sum(world.paths("GET").count(f"/pages/{k}") for k in kids)
    assert len(kids) <= reads < len(kids) + passes
    assert {world.block_reads(k) for k in kids} == {1}
    assert world.detail()["changes"]["cursor"] == ""


def test_a_generation_ends_with_more_data_sources_than_a_pass_can_query(
    world: Workspace, monkeypatch: pytest.MonkeyPatch
) -> None:
    sources = [oid(10 + i, "5") for i in range(30)]
    rows = [oid(10 + i, "6") for i in range(30)]
    for i, (data_source_id, row) in enumerate(zip(sources, rows, strict=True)):
        world.add_database(oid(10 + i, "d"), ROOT, [data_source_id])
        world.add_row(row, data_source_id)
    _generation(world)
    assert world.written() == {ROOT, *rows}
    _pace(world, monkeypatch, 20)  # fewer requests a pass than data sources
    _set_detail(world, last_complete_at="2000-01-01T00:00:00+00:00")
    _run(full=True)
    cut = world.detail()
    assert cut["cut_reason"] and cut["last_complete_at"] == "2000-01-01T00:00:00+00:00"
    assert cut["traversal"]["phase"] == "listing"
    _generation(world)
    trav = _traversal(world)
    assert (trav["generation"], trav["incomplete"]) == (2, False)
    assert set(world.detail()["data_sources"]) == set(sources)
    assert world.written() == {ROOT, *rows}


def test_a_generation_over_several_turns_reads_each_page_once_and_an_edit_once_more(
    world: Workspace,
) -> None:
    kids = _children(world, 100)
    _run()
    first = [k for k in kids if k in world.written()]
    assert first and len(first) < len(kids)
    edited_page = first[0]
    world.edit(edited_page, iso_utc_ms(world.now + timedelta(minutes=1)), "Edited.")
    world.unlisted.discard(edited_page)  # the search lists an edit
    world.now += timedelta(minutes=10)
    _generation(world)
    _run()  # the stamp has moved past the edit: nothing to read again
    assert world.written() == {ROOT, *kids}
    reads = {k: world.block_reads(k) for k in kids}
    assert reads.pop(edited_page) == 2
    assert set(reads.values()) == {1}
    assert world.docs[world.uri(edited_page)]["input"].content.startswith("Edited.")


def test_a_generation_s_listing_holds_each_page_it_handled_and_ends_with_it(
    world: Workspace,
) -> None:
    """Fails when the listing a generation begins holds the most pages one of its turns
    handled in place of their sum, or ends with a turn the generation goes on after, as
    one that left a failed query of a data source for the next."""
    kids = _children(world, 100)
    world.add_database(DB1, ROOT, [DS1])
    rows = [oid(1, "6"), oid(2, "6")]
    for row in rows:
        world.add_row(row, DS1)
    world.unlisted.update(rows)
    _fail_once(world, f"/data_sources/{DS1}/query")
    listings: list[passes.ListingProgress | None] = []
    while not listings or _traversal(world)["phase"] != "done":
        assert len(listings) < 60, "the generation never finished"
        _run()
        listings.append(passes.ListingProgress.of(world.detail()))
    *going, last = listings
    assert going and all(g is not None and not g.ended_at for g in going)
    assert len(world.queries(DS1)) == 2
    assert last is not None and last.ended_at
    assert last.base_done == len({ROOT, *kids, *rows}) == len(world.written())


def test_a_copy_with_no_map_is_read_again_by_the_next_generation(world: Workspace) -> None:
    """Fails when the traversal skips a copy written with no turn map for its unchanged
    revision: no other read maps its blocks' authors."""
    _generation(world)
    # As a build that wrote pages with no turn map left the copy.
    world.docs[world.uri(ROOT)]["metadata"].pop("source_item_type")
    world.docs[world.uri(ROOT)]["turn_map"] = None
    world.now += timedelta(minutes=10)
    world.ledger.clear()
    _generation(world, full=True)
    assert world.block_reads(ROOT) == 1
    assert world.docs[world.uri(ROOT)]["metadata"]["source_item_type"] == "other_document"
    assert world.docs[world.uri(ROOT)]["turn_map"] is not None
    world.ledger.clear()
    _generation(world, full=True)
    assert world.block_reads(ROOT) == 0


def test_an_edit_whose_copy_has_no_map_is_read_again_by_the_next_round(world: Workspace) -> None:
    """Fails when the round of edits skips a copy that holds the listed edit but no turn map:
    the round lists that edit again, and no generation is due to read the page."""
    _generation(world)
    world.now += timedelta(minutes=10)
    world.edit(ROOT, iso_utc_ms(world.now - timedelta(minutes=5)), "Edited page.")
    _run()
    world.docs[world.uri(ROOT)]["turn_map"] = None  # its map's write failed after its row
    world.ledger.clear()
    _run()
    assert world.block_reads(ROOT) == 1
    assert world.docs[world.uri(ROOT)]["turn_map"] is not None
    world.ledger.clear()
    _run()
    assert world.block_reads(ROOT) == 0


def test_an_unshared_page_retires_after_the_generation(world: Workspace) -> None:
    gone = oid(9)
    world.add_page(gone, under_page(ROOT))
    _generation(world)
    old = world.uri(gone)
    world.unshared.add(gone)
    _generation(world, full=True)
    assert world.written() == {ROOT}
    assert _mechanisms(world) == {old: "listing"}


def test_a_failed_lookup_retires_nothing(world: Workspace) -> None:
    unsure = oid(9)
    world.add_page(unsure, under_page(ROOT))
    _generation(world)
    world.answers[f"/pages/{unsure}"] = httpx.Response(503)
    _generation(world, full=True)
    assert world.written() == {ROOT, unsure} and world.removals == []


def test_a_rate_limit_while_retiring_stops_the_phase_which_resumes(world: Workspace) -> None:
    gone = oid(9)
    world.add_page(gone, under_page(ROOT))
    _generation(world)
    _forget(world, gone)  # only the generation's end looks it up
    world.blocks[ROOT] = world.blocks[ROOT][:1]
    world.unlisted.add(gone)
    world.answers[f"/pages/{gone}"] = httpx.Response(429)
    _run(full=True)
    assert world.detail()["status"] == "rate_limited"
    assert _traversal(world)["phase"] == "retiring" and gone in world.written()
    del world.answers[f"/pages/{gone}"]
    world.unshared.add(gone)
    _run()
    assert _traversal(world)["phase"] == "done" and world.written() == {ROOT}


def test_a_data_source_too_large_for_one_query_is_split_by_creation_time(
    world: Workspace, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "knowledge_source_sync_documents_per_turn", 1_000)
    world.add_database(DB1, ROOT, [DS1])
    world.window_rows = 150  # an incomplete answer spans two result pages
    rows = [oid(1_000 + i, "6") for i in range(250)]
    for i, row in enumerate(rows):
        created = iso_utc_ms(world.now - timedelta(days=30) + timedelta(minutes=i))
        world.add_row(row, DS1, created=created)
    world.unlisted.update(rows)
    _generation(world)
    assert world.written() == {ROOT, *rows}
    trav = _traversal(world)
    assert trav["partitioned_queries"] >= 2 and not trav["incomplete"]
    # A window's next result page is read only when its answer is whole.
    for body in world.queries(DS1):
        if "start_cursor" in body:
            low, high = (next(iter(t["created_time"].values())) for t in body["filter"]["and"])
            held = sum(low <= world.pages[r]["created_time"] < high for r in rows)
            assert held <= world.window_rows


def test_a_window_s_rows_are_read_a_result_page_at_a_time_across_turns(
    world: Workspace,
) -> None:
    world.add_database(DB1, ROOT, [DS1])
    rows = [oid(1_000 + i, "6") for i in range(250)]
    for i, row in enumerate(rows):
        created = iso_utc_ms(world.now - timedelta(days=30) + timedelta(minutes=i))
        world.add_row(row, DS1, created=created)
    world.unlisted.update(rows)
    sent: list[int] = []
    for _ in range(30):
        before = len(world.queries(DS1))
        _run()
        sent.append(len(world.queries(DS1)) - before)
        if _traversal(world)["phase"] == "done":
            break
    assert world.written() == {ROOT, *rows}
    # 40 rows a turn span two result pages of 100 at most: no turn queries further ahead.
    assert len(sent) > 3 and max(sent) <= 2
    assert {world.block_reads(r) for r in rows} == {1}


def test_a_row_s_creation_time_in_another_form_is_no_window_s_resume_point(
    world: Workspace,
) -> None:
    """Fails when a turn cut inside a window puts back the rest from a creation time the
    query refuses as a bound: every later turn would stop on that entry."""
    world.add_database(DB1, ROOT, [DS1])
    rows = [oid(1_000 + i, "6") for i in range(60)]
    for i, row in enumerate(rows):
        created = world.now - timedelta(days=30) + timedelta(minutes=i)
        world.add_row(row, DS1, created=created.isoformat())  # an offset, not a Z
    world.unlisted.update(rows)
    assert _generation(world) > 1
    assert world.written() == {ROOT, *rows}


def test_a_window_whose_query_fails_once_is_sent_again_and_the_generation_retires(
    world: Workspace,
) -> None:
    gone = oid(9)
    world.add_page(gone, under_page(ROOT))
    world.add_database(DB1, ROOT, [DS1])
    rows = [oid(1, "6"), oid(2, "6")]
    for row in rows:
        world.add_row(row, DS1)
    world.unlisted.update(rows)  # the window's query alone lists the rows
    _generation(world)
    old = world.uri(gone)
    world.now += timedelta(minutes=1)
    world.unshared.add(gone)
    _fail_once(world, f"/data_sources/{DS1}/query")
    world.ledger.clear()
    _generation(world, full=True)
    assert len(world.queries(DS1)) == 2
    assert world.written() == {ROOT, *rows}
    assert _mechanisms(world) == {old: "listing"}
    assert not _traversal(world)["incomplete"]
    assert world.detail()["full_listed_at"] == world.now.isoformat()


def test_a_window_whose_query_fails_every_try_leaves_the_generation_incomplete(
    world: Workspace,
) -> None:
    gone = oid(9)
    world.add_page(gone, under_page(ROOT))
    world.add_database(DB1, ROOT, [DS1])
    world.add_row(oid(1, "6"), DS1)
    _generation(world)
    listed = world.detail()["full_listed_at"]
    world.now += timedelta(minutes=1)
    world.unshared.add(gone)
    world.answers[f"/data_sources/{DS1}/query"] = httpx.Response(503)
    world.ledger.clear()
    _generation(world, full=True)
    assert len(world.queries(DS1)) == 3  # one a pass
    assert gone in world.written() and world.removals == []
    assert _traversal(world)["incomplete"]
    # No full reading is recorded, so the next generation is due as soon as it was.
    assert world.detail()["full_listed_at"] == listed


def test_a_window_still_incomplete_at_one_second_leaves_the_generation_retiring_nothing(
    world: Workspace, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "knowledge_source_sync_documents_per_turn", 1_000)
    gone = oid(9)
    world.add_page(gone, under_page(ROOT))
    world.add_database(DB1, ROOT, [DS1])
    _generation(world)
    world.window_rows = 100
    same = iso_utc_ms(world.now - timedelta(days=3))
    for i in range(150):
        world.add_row(oid(2_000 + i, "6"), DS1, created=same)
    world.unshared.add(gone)
    _generation(world, full=True)
    assert gone in world.written() and world.removals == []
    assert _traversal(world)["incomplete"]
    assert world.detail()["error"].endswith("workspace reading incomplete: nothing retired")


def test_a_page_an_incomplete_search_omits_is_listed_by_the_traversal_and_not_looked_up(
    world: Workspace, monkeypatch: pytest.MonkeyPatch
) -> None:
    page_id = oid(3)
    world.add_page(page_id, under_page(ROOT))
    _generation(world)
    looked_up: list[str] = []
    gone = walk._page_gone

    async def spy(t: Any, file_id: str) -> bool | None:
        looked_up.append(file_id)
        return await gone(t, file_id)

    monkeypatch.setattr(walk, "_page_gone", spy)
    world.unlisted.add(page_id)
    world.search_incomplete = True
    _generation(world, full=True)
    assert page_id in world.written() and page_id not in looked_up
    assert _traversal(world)["search_incomplete"] >= 1


def test_a_stored_page_nothing_lists_is_kept_and_read_again_from_where_it_sits(
    world: Workspace,
) -> None:
    page_id = oid(3)
    world.add_page(page_id, under_page(ROOT))
    _generation(world)
    _forget(world, page_id)
    world.blocks[ROOT] = world.blocks[ROOT][:1]
    world.unlisted.add(page_id)
    _generation(world, full=True)
    assert page_id in world.written() and world.removals == []
    assert world.detail()["child_pages"][page_id] == f"{ROOT}|k2"
    world.edit(page_id, iso_utc_ms(world.now - timedelta(days=1)), "Kept.")
    _generation(world, full=True)
    assert world.detail()["child_pages"][page_id] == f"{ROOT}|3"
    assert world.docs[world.uri(page_id)]["input"].content.startswith("Kept.")


def test_a_rate_limit_mid_traversal_keeps_the_queue_and_the_next_turn_resumes(
    world: Workspace,
) -> None:
    kids = _children(world, 100)
    gone = oid(9)
    world.add_page(gone, under_page(ROOT))
    _generation(world)
    world.unshared.add(gone)
    for page_id in kids:
        world.edit(page_id, iso_utc_ms(world.now - timedelta(days=1)), "Second.")
    world.ledger.clear()
    for page_id in kids:
        world.answers[f"/blocks/{page_id}/children"] = httpx.Response(429)
    _run(full=True)
    detail = world.detail()
    assert detail["status"] == "rate_limited" and detail["queue"]
    assert detail["checkpoint_at"] and world.removals == []
    (limited,) = [k for k in kids if world.block_reads(k)]
    world.answers.clear()
    _generation(world)
    assert world.written() == {ROOT, *kids}
    reads = {k: world.block_reads(k) for k in kids}
    assert reads.pop(limited) == 2 and set(reads.values()) == {1}
    assert "Second." in world.docs[world.uri(limited)]["input"].content


def test_a_page_whose_read_fails_once_is_read_again_by_a_later_turn(world: Workspace) -> None:
    kid = oid(3)
    world.add_page(kid, under_page(ROOT))
    _fail_once(world, f"/blocks/{kid}/children")
    _generation(world)
    assert kid not in world.written()
    assert world.detail()["child_pages"][kid] == f"{ROOT}|r1"
    _run()
    assert kid in world.written() and world.block_reads(kid) == 2
    # An edit whose page read fails: the stamp moves past it, and the next turn reads it.
    world.now += timedelta(minutes=10)
    edited = iso_utc_ms(world.now - timedelta(minutes=5))
    world.edit(kid, edited, "Edited.")
    _fail_once(world, f"/pages/{kid}")
    _run()
    assert world.detail()["changes"]["since"] == edited
    assert not world.docs[world.uri(kid)]["input"].content.startswith("Edited.")
    _run()
    assert world.docs[world.uri(kid)]["input"].content.startswith("Edited.")
    assert world.detail()["child_pages"][kid] == f"{ROOT}|1"


def test_an_incomplete_search_page_keeps_the_stamp_of_the_edits_for_the_next_round(
    world: Workspace,
) -> None:
    _generation(world)
    since, stamp = world.detail()["changes"]["since"], world.states["wiki"]["state_value"]
    world.now += timedelta(minutes=10)
    edited = iso_utc_ms(world.now - timedelta(minutes=5))
    world.edit(ROOT, edited, "Edited.")
    world.search_incomplete = True
    _run()
    assert world.docs[world.uri(ROOT)]["input"].content.startswith("Edited.")
    assert world.detail()["changes"]["since"] == since
    assert world.states["wiki"]["state_value"] == stamp
    world.search_incomplete = False
    _run()
    assert world.detail()["changes"]["since"] == edited
    assert world.block_reads(ROOT) == 2  # listed again, but its copy holds the edit


def test_an_edit_whose_read_keeps_failing_is_read_by_a_later_turn(world: Workspace) -> None:
    kid = oid(3)
    world.add_page(kid, under_page(ROOT))
    _generation(world)
    world.now += timedelta(minutes=10)
    edited = iso_utc_ms(world.now - timedelta(minutes=5))
    world.edit(kid, edited, "Edited.")
    world.answers[f"/pages/{kid}"] = httpx.Response(503)
    _run()
    _run()
    assert world.detail()["changes"]["since"] == edited
    assert world.detail()["child_pages"][kid] == f"{ROOT}|r1"
    assert _traversal(world)["phase"] == "done"
    del world.answers[f"/pages/{kid}"]
    _run()
    assert world.docs[world.uri(kid)]["input"].content.startswith("Edited.")
    assert world.detail()["child_pages"][kid] == f"{ROOT}|1"


def test_a_retry_request_keeps_the_generation_and_reads_a_given_up_page_again(
    world: Workspace,
) -> None:
    _children(world, 100)
    stuck = oid(9)
    world.add_page(stuck)
    world.answers[f"/blocks/{stuck}/children"] = httpx.Response(400)  # refused: given up
    for _ in range(10):
        _run()
        if failures.wait_passes(world.detail()["file_waits"].get(stuck)) == (
            failures.GIVE_UP_PASSES
        ):
            break
    else:
        raise AssertionError("the page was never given up")
    assert stuck not in world.written() and _traversal(world)["generation"] == 1
    del world.answers[f"/blocks/{stuck}/children"]
    reads = world.block_reads(stuck)
    detail = world.detail()
    _set_detail(world, **(source_ops.request_over(detail, full=False, retry=["item"]) or {}))
    _run()
    assert _traversal(world)["generation"] == 1
    assert stuck in world.written() and world.block_reads(stuck) == reads + 1


def test_a_request_during_a_generation_starts_one_new_generation(world: Workspace) -> None:
    kids = _children(world, 100)
    _run()
    assert _traversal(world)["generation"] == 1
    for page_id in kids:
        world.answers[f"/blocks/{page_id}/children"] = httpx.Response(429)
    _run(full=True)  # the request stays: the turn is rate limited
    assert _traversal(world)["generation"] == 2 and world.detail()["full"]
    world.answers.clear()
    _run()
    _run()
    assert _traversal(world)["generation"] == 2
    _generation(world)
    assert _traversal(world)["generation"] == 2
    assert "full" not in world.detail() and "requested_at" not in world.detail()
    # The pages the first generation had found and not handled were carried into the new one.
    assert world.written() == {ROOT, *kids}


def test_the_state_reads_back_the_same_from_either_store(world: Workspace) -> None:
    kids = _children(world, 100)
    world.add_database(DB1, kids[0], [DS1])
    world.add_row(oid(1, "6"), DS1)
    _run()
    written = world.detail()
    assert written["queue"] and written["child_pages"] and written["data_sources"]
    keys = ("traversal", "changes", "child_pages", "data_sources", "queue")
    row = source_store.state_row("id-wiki", world.states["wiki"]["state_value"], written)
    members = [(name, text) for name, held in row.members.items() for text in held.values()]
    assert set(row.members) == {"child_pages", "data_sources"}
    from_postgres = json.loads(source_store.spliced(row.detail, members))

    class _CH:
        rows: list[dict[str, Any]] = []

        async def insert(self, table: str, rows: list[dict[str, Any]]) -> None:
            self.rows.extend(rows)

    ch = _CH()
    asyncio.run(
        _WRITE_STATE(
            "acme", "eng", "wiki", source_id="id-wiki", state_value="", detail=written, ch=ch
        )
    )
    from_clickhouse = json.loads(ch.rows[0]["detail"])
    for key in keys:
        assert from_postgres[key] == written[key] == from_clickhouse[key], key


def test_the_queue_holds_a_bounded_number_of_pages_and_the_rest_wait_in_their_marks(
    world: Workspace, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(walk, "NOTION_QUEUE_MAX", 30)
    kids = _children(world, 120)
    most, waited = 0, 0
    for _ in range(40):
        _run()
        detail = world.detail()
        pages = [v for v in detail["queue"].values() if v.startswith("p:")]
        most = max(most, len(pages))
        waiting = [v for v in detail["child_pages"].values() if v.endswith("|p1")]
        waited = max(waited, len(waiting))
        if detail["traversal"]["phase"] != "listing":
            assert not waiting  # retiring only once every waiting page was handled
            break
    else:
        raise AssertionError("the generation never finished")
    assert 0 < most <= 30 and waited > 0
    assert world.written() == {ROOT, *kids}
    assert {world.block_reads(k) for k in kids} == {1}


def _turn(
    children: dict[str, str], generation: int, ex: kind.Exclusions | None = None
) -> walk._WorkspaceTurn:
    src = KnowledgeSource(
        org="acme",
        namespace="eng",
        name="wiki",
        kind="notion",
        source_id="id-wiki",
        items=[{"type": "workspace"}],
    )
    run = source_sync.Pass(budget=PassBudget(0.0, 600.0), left=10)
    return walk._WorkspaceTurn(
        src,
        TOKEN,
        source_sync.TurnResult(),
        run,
        {},
        kind.Traversal(generation=generation, phase="listing", search_step="queue"),
        ex or kind.Exclusions(),
        children=children,
        data_sources={},
        queue={},
    )


def test_a_page_waiting_from_an_older_generation_is_not_refilled() -> None:
    old, now = oid(1, "a"), oid(2, "a")
    t = _turn({old: f"{ROOT}|p1", now: f"{ROOT}|p2", ROOT: "|2"}, 2)
    assert walk._refill(t)
    assert t.queue == {now: f"p:{ROOT}"}


def test_a_new_generation_leaves_a_row_of_an_excluded_data_source_unread() -> None:
    row, page = oid(1, "6"), oid(1, "a")
    ex = kind.Exclusions(data_sources=frozenset({DS2}))
    t = _turn({row: f"{DS2}|-1", page: "|1"}, 1, ex)
    t.trav.phase = "done"
    walk._start(t, {}, datetime.now(UTC), "")
    assert t.queue == {page: "p:"}


def test_a_switch_to_a_page_item_leaves_its_turns_none_of_the_workspace_s_pages(
    world: Workspace, monkeypatch: pytest.MonkeyPatch
) -> None:
    theirs, kid = oid(3), oid(4)
    world.add_page(theirs, under_page(ROOT), creator=PERSON)
    world.add_page(kid, under_page(ROOT))
    world.add_page(OTHER)
    workspace = world.source([{"type": "exclude_creator", "id": PERSON}])
    _generation(world)
    assert world.written() == {ROOT, kid, OTHER}
    one_page = replace(workspace, items=[{"type": "page", "id": OTHER}])
    traverse = walk.walk

    async def switched_meanwhile(*args: Any) -> None:
        await traverse(*args)
        world.sources[:] = [one_page]  # the update lands before the turn records its state

    monkeypatch.setattr(walk, "walk", switched_meanwhile)
    _run()
    assert not {kind.CHILD_PAGES, *kind.WALK_KEYS} & world.detail().keys()
    before = len(world.upserts)
    _fail_once(world, f"/pages/{kid}")
    _run(full=True)
    assert theirs not in world.written()
    assert {u.metadata["ingested_from"] for u in world.upserts[before:]} <= {OTHER}


def test_a_moved_page_s_held_old_copy_is_deferred_and_its_new_copy_kept(
    world: Workspace, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a generation lists a page that moved at the address of the old copy a
    hold keeps, in the turn that wrote the new copy or a later one: that copy's deferral
    is cancelled, or its new copy retired as moved. Fails too when a later generation
    takes the held old copy for the page's stored one and reads its blocks again."""
    page_id = oid(3)
    world.add_page(page_id, under_page(ROOT))
    _children(world, 30)  # read over a generation's later turns
    _generation(world)
    old = world.uri(page_id)
    deferred: dict[str, str] = {}
    cancelled: list[str] = []

    async def held(org: str, ns: str, uris: Any, **_: Any) -> dict[str, tuple[int, ...]]:
        return {uri: (1,) for uri in uris if uri == old}

    async def defer(org: str, ns: str, docs: Any, *, decided: Any, **_: Any) -> int:
        deferred.update(dict.fromkeys(docs, decided.mechanism))
        return len(docs)

    async def waiting(org: str, ns: str, **_: Any) -> set[str]:
        return set(deferred)

    async def cancel(src: Any, uris: set[str], pass_id: str) -> None:
        cancelled.extend(uris)
        for uri in uris:
            deferred.pop(uri)

    monkeypatch.setattr(source_sync.legal_holds, "held_documents", held)
    monkeypatch.setattr(source_sync.document_removals, "defer_restorable", defer)
    monkeypatch.setattr(source_sync.document_removals, "deferred_uris", waiting)
    monkeypatch.setattr(source_sync, "_cancel_relisted", cancel)
    # Renamed: its new address sorts before the old one, as the store reads copies.
    world.now += timedelta(minutes=1)
    world.pages[page_id]["url"] = new = "https://pages.example.com/0-renamed"
    world.edit(page_id, iso_utc_ms(world.now - timedelta(minutes=30)))
    # One turn writes the new copy, defers the old and retires.
    assert _generation(world, full=True) == 1
    reads = world.block_reads(page_id)
    # A later edit elsewhere: past the generation's first turn, no reading of the edits
    # writes the moved page again, and its last turn lists the page from its copies.
    world.now += timedelta(minutes=1)
    world.edit(ROOT, iso_utc_ms(world.now - timedelta(minutes=10)))
    _pace(world, monkeypatch, 15)
    assert _generation(world, full=True) > 1
    assert world.block_reads(page_id) == reads  # its new copy holds its revision
    assert deferred == {old: "lookup"} and cancelled == []
    assert world.removals == [] and {old, new} <= world.docs.keys()


def test_writes_only_home(world: Workspace) -> None:
    kids = _children(world, 5)
    world.add_database(DB1, kids[0], [DS1])
    world.add_row(oid(1, "6"), DS1)
    _generation(world)
    namespace = home(world.sources[0])[0]
    assert world.upserts
    assert {(u.org, u.namespace) for u in world.upserts} == {(world.sources[0].org, namespace)}
    assert all(notion.valid_id(k) for k in world.detail()["child_pages"])

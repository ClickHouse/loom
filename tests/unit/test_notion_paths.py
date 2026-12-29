"""What a page store source exposes and how one person's own account lists it
(`server.knowledge.app.notion_paths`, `kinds.notion`): the roots of a workspace source with
the pages under each, from its sync state or from a preview of the search, capped and
hashed without their counts; and the listing, lookup and fetch of the pages a person can
open, on the in-memory page store, where each person's token opens only what was shared
with them. Every object is invented here."""

from __future__ import annotations

import inspect
import json
import typing
from collections.abc import AsyncIterator, Callable, Mapping
from datetime import UTC, datetime
from typing import Any

import httpx
import pytest

from server.clients import notion, upstream_draw
from server.clients._checked_access import Credential
from server.core import label_scope
from server.core.label_scope import LabelScope
from server.knowledge.app import notion_paths
from server.knowledge.app import source_sync as sync
from server.knowledge.app import source_sync_notion as pages
from server.knowledge.domain.kinds import (
    EXPOSURE_ROOTS_MAX,
    Exposure,
    ListedItem,
    NativeDocument,
)
from server.knowledge.domain.kinds import notion as kind
from server.knowledge.domain.observed import Fetched, FetchFailure
from server.knowledge.domain.sources import SYNC_WORKER_ACTOR, KnowledgeSource
from server.knowledge.store import sources as store
from server.settings import settings
from tests.unit.clickhouse_local import CLICKHOUSE, LocalCH, ddl
from tests.unit.notion_fake import (
    EDITED,
    TOKEN,
    PageStore,
    oid,
    paragraph,
    under_block,
    under_page,
)

X, Y = "person-x-own-token", "person-y-own-token"


def _url(page_id: str, title: str = "Plan") -> str:
    """A page's link as the store gives it: its title, then its id without dashes."""
    return f"https://www.notion.so/{title}-{page_id.replace('-', '')}"


def _bare(page_id: str) -> str:
    return f"https://www.notion.so/{page_id.replace('-', '')}"


@pytest.fixture
def fake(monkeypatch: pytest.MonkeyPatch, draw_scope: upstream_draw.DrawScope) -> PageStore:
    store_ = PageStore()
    client = httpx.AsyncClient(transport=httpx.MockTransport(store_.answer))
    monkeypatch.setattr(notion, "get_client", lambda: client)
    return store_


def _source(items: list[dict[str, Any]]) -> KnowledgeSource:
    return KnowledgeSource(
        org="acme", namespace="docs", name="wiki", kind="notion", source_id="s1", items=items
    )


def _rooted(exposure: Exposure) -> list[tuple[str, str, int | None]]:
    return [(r.id, r.kind, r.items) for r in exposure.roots]


def _titled(exposure: Exposure) -> list[tuple[str, str]]:
    return [(r.id, r.title) for r in exposure.roots]


def _stored(
    monkeypatch: pytest.MonkeyPatch, state: dict[str, Any], titles: dict[str, str] | None = None
) -> list[Any]:
    """The store holds `state` for the source, and copies titled `titles`, by item id; the
    reads it answers, in order."""
    asked: list[Any] = []

    async def read_states(org: str, ns: str, names: Any, **kw: Any) -> dict[str, Any]:
        asked.append((org, ns, dict(names), kw))
        return {"wiki": {"state_value": "", "detail": json.dumps(state)}}

    async def copy_titles(org: str, ns: str, tag: str, ids: Any) -> dict[str, str]:
        asked.append(sorted(ids))
        return {i: t for i, t in (titles or {}).items() if i in ids}

    monkeypatch.setattr(notion_paths.store, "read_states", read_states)
    monkeypatch.setattr(notion_paths.store, "copy_titles", copy_titles)
    return asked


def _data_source(data_source_id: str, title: str) -> dict[str, Any]:
    return {"object": "data_source", "id": data_source_id, "title": [{"plain_text": title}]}


# -- what a stored workspace source exposes ------------------------------------------


R1, R2, R3, DS, TOP_DS, GONE, EXCLUDED = (oid(n, "a") for n in range(1, 8))


def _state(*, phase: str = "done") -> dict[str, Any]:
    """A workspace source's state after three readings: R1 holds 100 pages and 20 more
    under its first; R2 a data source of 30 rows; R3 nothing; a data source at the top 5
    rows; one page sits under a block no reading reached, one was found gone and one is
    kept out by an exclusion, with a page under it."""
    held, marks = {R1: "", R2: "", R3: ""}, {}
    children = [oid(n, "b") for n in range(100)]
    held.update(dict.fromkeys(children, R1))
    held.update(dict.fromkeys((oid(n, "c") for n in range(20)), children[0]))
    held.update(dict.fromkeys((oid(n, "d") for n in range(30)), DS))
    held.update(dict.fromkeys((oid(n, "e") for n in range(5)), TOP_DS))
    held[oid(1, "f")] = oid(9, "9")  # a block's id
    held[GONE], marks[GONE] = R1, kind.GONE
    held[EXCLUDED], marks[EXCLUDED] = R1, kind.EXCLUDED
    held[oid(2, "f")] = EXCLUDED
    return {
        kind.CHILD_PAGES: {
            p: kind.entry(h, kind.mark_of(marks.get(p, kind.HANDLED), 3)) for p, h in held.items()
        },
        kind.DATA_SOURCES: {DS: kind.entry(R2, "3"), TOP_DS: kind.entry("", "3")},
        kind.TRAVERSAL: {"generation": 3, "phase": phase},
    }


def test_a_stored_workspace_exposes_its_roots_with_the_pages_under_each() -> None:
    found = kind.exposure_from_state(_state())
    assert _rooted(found) == [
        (R1, "page", 120),
        (R2, "page", 30),
        (TOP_DS, "data_source", 5),
        (R3, "page", 0),
    ]
    # The page under an unread block; the one found gone and those an exclusion keeps out
    # count nowhere.
    assert (found.other, found.counted, found.more_roots) == (1, 3 + 120 + 30 + 5 + 1, 0)
    assert found.complete and found.narrower == "not_reported" and found.flagged == ()


def test_a_reading_under_way_leaves_the_exposure_incomplete() -> None:
    assert not kind.exposure_from_state(_state(phase="listing")).complete
    assert not kind.exposure_from_state({}).complete


def test_a_chain_of_holders_that_loops_counts_under_no_root() -> None:
    a, b = oid(1), oid(2)
    found = kind.exposure_tree({R1: "", a: b, b: a}, {}, complete=True)
    assert (_rooted(found), found.other, found.counted) == ([(R1, "page", 0)], 2, 3)


def test_past_the_cap_the_largest_roots_are_kept_and_the_rest_counted() -> None:
    roots = [oid(n, "a") for n in range(250)]
    held = dict.fromkeys(roots, "")
    for n, root in enumerate(roots):
        held.update(dict.fromkeys((oid(n * 10 + i, "b") for i in range(n % 7)), root))
    found = kind.exposure_tree(held, {}, complete=True)
    ranked = sorted(roots, key=lambda r: (-(roots.index(r) % 7), r))
    assert [r.id for r in found.roots] == ranked[:EXPOSURE_ROOTS_MAX]
    assert found.more_roots == 250 - EXPOSURE_ROOTS_MAX == 50


def test_the_confirmation_hash_ignores_counts_and_titles_and_not_a_new_root() -> None:
    first = kind.exposure_tree({R1: "", oid(1): R1}, {}, complete=True)
    grown = kind.exposure_tree({R1: "", oid(1): R1, oid(2): R1}, {}, complete=True)
    assert first.roots[0].items != grown.roots[0].items
    assert first.hash_parts() == grown.hash_parts() == first.titled({R1: "Plan"}).hash_parts()
    added = kind.exposure_tree({R1: "", R2: "", oid(1): R1}, {}, complete=True)
    assert added.hash_parts() != first.hash_parts()


def test_a_reading_that_stopped_short_hashes_no_root_only_that_it_did() -> None:
    short = kind.exposure_tree({R1: "", oid(1): R1}, {}, complete=False)
    added = kind.exposure_tree({R1: "", R2: "", oid(1): R1}, {}, complete=False)
    whole = kind.exposure_tree({R1: "", oid(1): R1}, {}, complete=True)
    assert short.roots_digest == added.roots_digest == ""
    assert short.hash_parts() == added.hash_parts() != whole.hash_parts()


def test_a_root_that_moves_across_the_cap_leaves_the_hash_unchanged() -> None:
    roots = [oid(n, "a") for n in range(EXPOSURE_ROOTS_MAX + 1)]
    first = kind.exposure_tree(dict.fromkeys(roots, ""), {}, complete=True)
    # The root past the cap gains a page and ranks first: another root leaves the named.
    grown = kind.exposure_tree(
        {**dict.fromkeys(roots, ""), oid(1, "b"): roots[-1]}, {}, complete=True
    )
    assert roots[-1] not in {r.id for r in first.roots} and grown.roots[0].id == roots[-1]
    assert first.more_roots == grown.more_roots == 1
    assert first.hash_parts() == grown.hash_parts()


@pytest.mark.asyncio
async def test_a_stored_source_s_roots_are_titled_by_their_copies_and_the_store(
    fake: PageStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake.data_sources[TOP_DS] = _data_source(TOP_DS, "Tasks")
    asked = _stored(monkeypatch, _state(), {R1: "Handbook"})
    found = await notion_paths.exposure(_source([{"type": "workspace"}]), TOKEN)
    assert _titled(found) == [(R1, "Handbook"), (R2, ""), (TOP_DS, "Tasks"), (R3, "")]
    # The maps a Postgres state keeps by document are read too, and copies of pages alone.
    assert asked == [("acme", "docs", {"wiki": "s1"}, {"maps": True}), sorted([R1, R2, R3])]
    assert fake.paths() == [f"/data_sources/{TOP_DS}"]


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [403, 404])
async def test_a_root_the_store_no_longer_opens_stays_untitled(
    fake: PageStore, monkeypatch: pytest.MonkeyPatch, status: int
) -> None:
    # A data source unshared or deleted since the sync last opened it is still in the state.
    fake.answers[f"/data_sources/{TOP_DS}"] = httpx.Response(status)
    _stored(monkeypatch, _state())
    found = await notion_paths.exposure(_source([{"type": "workspace"}]), TOKEN)
    assert dict(_titled(found))[TOP_DS] == ""
    fake.answers[f"/data_sources/{TOP_DS}"] = httpx.Response(401)
    with pytest.raises(notion.CredentialRefused):
        await notion_paths.exposure(_source([{"type": "workspace"}]), TOKEN)


@pytest.mark.asyncio
async def test_the_title_reads_are_bounded_the_largest_root_first(
    fake: PageStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    larger, smaller = oid(1, "d"), oid(2, "d")
    rows = {oid(1, "e"): larger, oid(2, "e"): larger, oid(3, "e"): smaller}
    for data_source_id in (larger, smaller):
        fake.data_sources[data_source_id] = _data_source(data_source_id, "Rows")
    state = {
        kind.CHILD_PAGES: {
            p: kind.entry(h, kind.mark_of(kind.HANDLED, 1)) for p, h in rows.items()
        },
        kind.DATA_SOURCES: {larger: kind.entry("", "1"), smaller: kind.entry("", "1")},
    }
    _stored(monkeypatch, state)
    monkeypatch.setattr(notion_paths, "EXPOSURE_TITLE_READS", 1)
    found = await notion_paths.exposure(_source([{"type": "workspace"}]), TOKEN)
    assert _titled(found) == [(larger, "Rows"), (smaller, "")]
    assert fake.paths() == [f"/data_sources/{larger}"]


@pytest.mark.asyncio
async def test_a_source_that_names_its_pages_exposes_them_uncounted(
    fake: PageStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake.add_page(R1, title="Handbook")
    fake.databases[R2] = {"object": "database", "id": R2, "title": [{"plain_text": "Projects"}]}
    asked = _stored(monkeypatch, {}, {R1: "Handbook", R2: "Never asked"})
    items = [{"type": "page", "id": R1}, {"type": "database", "id": R2}]
    found = await notion_paths.exposure(_source(items), TOKEN)
    assert [(r.id, r.kind, r.items, r.title) for r in found.roots] == [
        (R1, "page", None, "Handbook"),
        (R2, "database", None, "Projects"),
    ]
    # A page is titled by its copy, a database as the store answers it.
    assert asked == [[R1]] and fake.paths() == [f"/databases/{R2}"]
    assert not found.complete
    # Before anything is stored, the page is titled as the store answers it too.
    fake.ledger.clear()
    assert await notion_paths.preview(items, TOKEN) == found
    assert fake.paths() == [f"/pages/{R1}", f"/databases/{R2}"]
    # Every root is named though none is counted, so another item moves the hash.
    assert kind.items_exposure(items[:1]).hash_parts() != found.hash_parts()


@pytest.mark.asyncio
async def test_a_preview_of_named_pages_titles_what_the_store_opens_within_its_bound(
    fake: PageStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake.add_page(R1, title="Handbook")
    fake.add_page(R2, title="Roadmap")
    items = [{"type": "page", "id": i} for i in (R1, R2, R3)]
    # R3 is one the store no longer has, or does not share with the integration.
    found = await notion_paths.preview(items, TOKEN)
    assert _titled(found) == [(R1, "Handbook"), (R2, "Roadmap"), (R3, "")]
    fake.ledger.clear()
    monkeypatch.setattr(notion_paths, "EXPOSURE_TITLE_READS", 1)
    bounded = await notion_paths.preview(items, TOKEN)
    assert _titled(bounded) == [(R1, "Handbook"), (R2, ""), (R3, "")]
    assert fake.paths() == [f"/pages/{R1}"]
    assert bounded.hash_parts() == found.hash_parts()


# -- what a source being added would expose -------------------------------------------

CREATOR = "e0000002-eeee-4eee-8eee-000000000002"


@pytest.mark.asyncio
async def test_a_preview_counts_the_search_under_its_roots_and_leaves_out_exclusions(
    fake: PageStore,
) -> None:
    fake.whole_search = True
    top, kept_out, row_source, excluded_source = oid(1), oid(2), oid(3, "3"), oid(4, "3")
    fake.add_page(top, title="Handbook")
    fake.add_page(oid(5), under_page(top))
    fake.add_page(oid(6), under_page(top))
    fake.add_database(oid(7, "2"), top, [row_source])
    fake.add_database(oid(8, "2"), top, [excluded_source])
    for n in range(3):
        fake.add_row(oid(10 + n), row_source)
    for n in range(2):
        fake.add_row(oid(20 + n), excluded_source)
    fake.add_page(kept_out, creator=CREATOR)
    fake.add_page(oid(30), under_page(kept_out))
    fake.add_page(oid(31), under_block(oid(9, "9")))
    items = [
        {"type": "workspace"},
        {"type": "exclude_data_source", "id": excluded_source},
        {"type": "exclude_creator", "id": CREATOR},
    ]
    found = await notion_paths.preview(items, TOKEN)
    assert [(r.id, r.title, r.items) for r in found.roots] == [(top, "Handbook", 5)]
    assert (found.other, found.counted, found.complete) == (1, 7, True)
    assert found.narrower == "not_reported"
    assert [b["filter"]["value"] for _, _, b in fake.ledger] == ["data_source", "page"]


@pytest.mark.asyncio
async def test_a_preview_of_partial_objects_keeps_out_by_data_source_alone(
    fake: PageStore,
) -> None:
    # The search answers partial objects: no creator, which only a read of the page gives.
    top, excluded_source = oid(1), oid(4, "3")
    fake.add_page(top, creator=CREATOR)
    fake.add_page(oid(2), under_page(top), creator=CREATOR)
    fake.add_database(oid(8, "2"), top, [excluded_source])
    fake.add_row(oid(20), excluded_source)
    items = [
        {"type": "workspace"},
        {"type": "exclude_data_source", "id": excluded_source},
        {"type": "exclude_creator", "id": CREATOR},
    ]
    found = await notion_paths.preview(items, TOKEN)
    assert (_rooted(found), found.counted) == ([(top, "page", 1)], 2)
    assert fake.paths("GET") == []


@pytest.mark.asyncio
async def test_a_preview_stops_at_its_bound_and_counts_pages_whose_parents_it_missed(
    fake: PageStore,
) -> None:
    oldest = oid(1, "a")
    fake.add_page(oldest, edited="2025-01-01T00:00:00.000Z")
    for n in range(50):
        fake.add_page(oid(n, "b"), under_page(oldest), edited="2026-06-01T00:00:00.000Z")
    for n in range(3_000):
        fake.add_page(oid(n, "c"), edited="2026-02-01T00:00:00.000Z")
    found = await notion_paths.preview([{"type": "workspace"}], TOKEN)
    assert len(fake.paths("POST")) == notion_paths.EXPOSURE_PREVIEW_PAGES
    # One result page of no data sources, then nineteen of pages, the newest first.
    assert (found.complete, found.counted, found.other) == (False, 1_900, 50)
    assert found.more_roots == 1_850 - EXPOSURE_ROOTS_MAX


@pytest.mark.asyncio
async def test_a_page_added_under_a_root_leaves_a_bounded_preview_s_hash_unchanged(
    fake: PageStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    # One result page of no data sources, then one of the hundred newest pages.
    monkeypatch.setattr(notion_paths, "EXPOSURE_PREVIEW_PAGES", 2)
    roots = [oid(n, "a") for n in range(101)]
    for root in roots:
        fake.add_page(root)
    first = await notion_paths.preview([{"type": "workspace"}], TOKEN)
    fake.add_page(oid(1, "b"), under_page(roots[50]), edited="2026-02-01T00:00:00.000Z")
    grown = await notion_paths.preview([{"type": "workspace"}], TOKEN)
    # The new page, edited last, moved a root out of what the bound reads.
    assert [len(e.roots) + e.more_roots for e in (first, grown)] == [100, 99]
    assert not first.complete and not grown.complete
    assert first.hash_parts() == grown.hash_parts()


@pytest.mark.asyncio
async def test_a_preview_the_store_answers_incomplete_is_incomplete_and_reads_on(
    fake: PageStore,
) -> None:
    top = oid(1)
    fake.add_page(top)
    for n in range(150):
        fake.add_page(oid(10 + n), under_page(top))
    fake.search_incomplete = True
    found = await notion_paths.preview([{"type": "workspace"}], TOKEN)
    assert not found.complete
    # Every result page is read: one of data sources, then two of pages.
    assert (_rooted(found), found.counted) == ([(top, "page", 150)], 151)
    assert len(fake.paths("POST")) == 3


# -- one person's own account ----------------------------------------------------------

P, Q, TRASHED, ROW = oid(1, "1"), oid(2, "1"), oid(3, "1"), oid(4, "1")
ROWS = oid(5, "3")


def _people(fake: PageStore) -> list[str]:
    """X opens P, Q, a page in the trash, a data source's row and 150 more pages; Y opens
    Q alone. Each page carries its link as the store gives it."""
    fake.add_page(P, url=_url(P), edited="2026-03-01T10:00:00.000Z")
    fake.add_page(Q, url=_url(Q, "Notes"), edited="2026-03-02T10:00:00.000Z")
    fake.add_page(TRASHED, url=_url(TRASHED))
    fake.pages[TRASHED]["in_trash"] = True
    fake.add_database(oid(6, "2"), P, [ROWS])
    fake.add_row(ROW, ROWS, url=_url(ROW, "Row"))
    more = [oid(n, "7") for n in range(150)]
    for page_id in more:
        fake.add_page(page_id, url=_url(page_id))
    for page_id in (P, Q, TRASHED, ROW, *more):
        fake.share(page_id, X)
    fake.share(Q, Y)
    return [_url(P), _url(Q, "Notes"), _url(ROW, "Row"), *(_url(m) for m in more)]


async def _listed(person: str) -> list[ListedItem]:
    return [item async for item in notion_paths.list_for(person)]


@pytest.mark.asyncio
async def test_a_person_s_listing_holds_exactly_the_pages_their_account_opens(
    fake: PageStore,
) -> None:
    expected = _people(fake)
    listed = await _listed(X)
    assert sorted(i.address for i in listed) == sorted(expected)
    edits = {i.address: i.edited_at for i in listed}
    assert edits[_url(P)] == datetime(2026, 3, 1, 10, tzinfo=UTC)
    # Two result pages, of pages alone, then the head again back to the listing's start:
    # no data source is listed.
    searched = [b for m, p, b in fake.ledger if p == "/search"]
    assert [b["filter"]["value"] for b in searched] == ["page", "page", "page"]
    assert [i.address for i in await _listed(Y)] == [_url(Q, "Notes")]


@pytest.mark.asyncio
async def test_a_listing_keeps_only_the_pages_its_source_reads(fake: PageStore) -> None:
    """Fails when a page the source's scope leaves out is listed, so its copy would be
    stored for every presenter who opens it."""
    _people(fake)
    kept = {P, ROW}
    listed = [
        item.address
        async for item in notion_paths.list_for(X, keep=lambda page: page.get("id") in kept)
    ]
    assert sorted(listed) == sorted([_url(P), _url(ROW, "Row")])
    assert notion_paths.page_id_of(_url(ROW, "Row")) == ROW


@pytest.mark.asyncio
async def test_a_page_edited_while_the_listing_reads_is_listed_once(
    fake: PageStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    expected = _people(fake)
    began = datetime(2026, 4, 1, 12, 0, 30, tzinfo=UTC)
    monkeypatch.setattr(notion_paths, "utc_now", lambda: began)
    listing = notion_paths.list_for(X)
    first = await anext(listing)
    assert first.address == _url(Q, "Notes")
    # Edited once the first result page is read, and stamped to the minute, before the
    # start: Q, listed, and the page the search lists last, on the second result page.
    # Both move to the head, and the pages between move one place on, so the second
    # result page starts on one already listed.
    oldest = oid(0, "7")
    for page_id in (Q, oldest):
        fake.edit(page_id, "2026-04-01T12:00:00.000Z")
    listed = [first, *[item async for item in listing]]
    assert sorted(i.address for i in listed) == sorted(expected)
    edits = {i.address: i.edited_at for i in listed}
    assert edits[_url(oldest)] == datetime(2026, 4, 1, 12, tzinfo=UTC)
    # The head is read once more, back to the first page edited before the start less
    # the settle margin.
    searched = [b.get("start_cursor") for m, p, b in fake.ledger if p == "/search"]
    assert searched == [None, "100", None]


@pytest.mark.asyncio
async def test_a_listing_the_store_answers_incomplete_raises(fake: PageStore) -> None:
    _people(fake)
    fake.search_incomplete = True
    with pytest.raises(notion.VendorError, match="incomplete"):
        await _listed(X)
    assert fake.paths() == ["/search"]


@pytest.mark.asyncio
async def test_a_page_the_search_answers_partially_is_read_for_its_link(fake: PageStore) -> None:
    _people(fake)
    partial = [{"object": "page", "id": i, "last_edited_time": EDITED} for i in (P, oid(9, "8"))]
    fake.answers["/search"] = httpx.Response(
        200, json={"results": partial, "has_more": False, "next_cursor": None}
    )
    assert [i.address for i in await _listed(X)] == [_url(P)]
    assert fake.paths("GET") == [f"/pages/{P}", f"/pages/{oid(9, '8')}"]


@pytest.mark.asyncio
async def test_a_lookup_answers_whether_the_person_opens_the_page_now(fake: PageStore) -> None:
    _people(fake)
    assert await notion_paths.lookup(X, _url(P))
    assert not await notion_paths.lookup(Y, _url(P))
    assert not await notion_paths.lookup(X, _url(TRASHED))
    assert await notion_paths.lookup(X, _url(ROW, "Row"))
    fake.ledger.clear()
    # A link without the title names the same page: one read of it.
    assert await notion_paths.lookup(X, _bare(P))
    assert fake.paths() == [f"/pages/{P}"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "address",
    [f"https://www.notion.so/{P.replace('-', '')}?v=0123", "https://example.com/x", ""],
)
async def test_an_address_of_no_page_is_answered_without_a_request(
    fake: PageStore, address: str
) -> None:
    _people(fake)
    assert not await notion_paths.lookup(X, address)
    with pytest.raises(ValueError, match="not a page address"):
        await notion_paths.fetch(X, address)
    assert fake.ledger == []


@pytest.mark.asyncio
async def test_a_fetch_composes_the_page_as_the_sync_writes_it_and_writes_nothing(
    fake: PageStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    _people(fake)
    written: list[NativeDocument] = []

    async def capture(src: Any, result: Any, f: Any, doc: NativeDocument, *a: Any) -> str:
        written.append(doc)
        return "written"

    monkeypatch.setattr(pages, "_write", capture)
    item = pages.page_item(fake.pages[P])
    turn = sync.TurnResult()
    read = await pages.read_page(TOKEN, turn, item)
    assert not isinstance(read, str)
    uri = sync.source_uri_of(item)
    await pages.write_page(
        _source([{"type": "workspace"}]), turn, item, uri, read, datetime.now(UTC)
    )
    fetched = await notion_paths.fetch(X, _bare(P))
    assert written == [fetched.doc] and fetched.doc.source_uri == _url(P)
    assert fetched.left_out == read.skipped
    with pytest.raises(notion.NotFound):
        await notion_paths.fetch(Y, _url(P))


@pytest.mark.asyncio
async def test_a_fetch_leaves_out_a_synced_copy_whose_content_is_another_page_s(
    fake: PageStore,
) -> None:
    """Fails when an observed copy holds the text of a block synced from another page,
    which only the fetching person may open while every presenter of this page reads the
    copy, or when the fetch reads that block at all. The sync under the integration's
    credential reads it as before."""
    _people(fake)
    copy, original = oid(7, "5"), oid(8, "5")
    fake.blocks[P] = [
        paragraph("Own text."),
        {
            "type": "synced_block",
            "id": copy,
            "has_children": True,
            "synced_block": {"synced_from": {"type": "block_id", "block_id": original}},
        },
    ]
    fake.blocks[original] = [paragraph("Text only the original's page holds.")]
    fetched = await notion_paths.fetch(X, _url(P))
    assert "Own text." in fetched.doc.text and "original's page" not in fetched.doc.text
    assert fetched.left_out == {"synced_block": 1}
    assert f"/blocks/{original}/children" not in fake.paths()
    read = await pages.read_blocks(TOKEN, P)
    assert "original's page" in read.markdown


def _mention(target: str, title: str) -> dict[str, Any]:
    """A rich-text run mentioning a page or database: its text is the target's title as
    the store answers it to the reading account."""
    return {
        "type": "mention",
        "mention": {"type": target, target: {"id": oid(9, "6")}},
        "plain_text": title,
        "annotations": {},
        "href": f"https://www.notion.so/{oid(9, '6').replace('-', '')}",
    }


@pytest.mark.asyncio
async def test_a_fetch_leaves_out_the_title_of_a_page_its_mention_names(fake: PageStore) -> None:
    """Fails when an observed copy holds the title a page or database mention reads with:
    the store answers it only to an account that opens the mentioned page, and the copy
    is stored for every presenter of this one. Each mention reads with no title, in the
    blocks and the properties alike, and is counted with the blocks left out; a mention of
    a person keeps its text, and the sync under the integration's credential keeps every
    title."""
    _people(fake)
    run = paragraph("See ")
    run["paragraph"]["rich_text"] += [
        _mention("page", "Acquisition plan"),
        {**_mention("user", "Ada"), "mention": {"type": "user", "user": {"id": "u1"}}},
    ]
    fake.blocks[P] = [run]
    fake.pages[P]["properties"]["Related"] = {
        "type": "rich_text",
        "rich_text": [_mention("database", "Board minutes")],
    }
    fetched = await notion_paths.fetch(X, _url(P))
    text = fetched.doc.text
    assert "Acquisition plan" not in text and "Board minutes" not in text
    assert f"See {kind.MENTION_LEFT_OUT}Ada" in text
    assert f"Related: {kind.MENTION_LEFT_OUT}" in text
    assert "notion.so" not in text
    # The mention in the blocks and the one in the properties.
    assert fetched.left_out == {pages.MENTION_SKIPPED: 2}
    read = await pages.read_blocks(X, P, other_pages=False)
    assert read.skipped == {pages.MENTION_SKIPPED: 1}
    read = await pages.read_blocks(TOKEN, P)
    assert "Acquisition plan" in read.markdown and read.skipped == {}


@pytest.mark.asyncio
async def test_a_page_the_person_cannot_open_now_is_neither_looked_up_nor_fetched(
    fake: PageStore,
) -> None:
    _people(fake)
    fake.pages[Q]["archived"] = True
    fake.answers[f"/pages/{P}"] = httpx.Response(403)
    for address in (_url(P), _url(TRASHED), _url(Q, "Notes")):
        assert not await notion_paths.lookup(X, address)
        with pytest.raises(notion.NotFound):
            await notion_paths.fetch(X, address)
    # No page's blocks were read.
    assert all(p.startswith("/pages/") for p in fake.paths())
    fake.answers[f"/pages/{P}"] = httpx.Response(401)
    with pytest.raises(notion.CredentialRefused):
        await notion_paths.fetch(X, _url(P))


@pytest.mark.asyncio
async def test_a_page_the_sync_writes_no_copy_of_is_not_fetched(
    fake: PageStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    _people(fake)
    fake.blocks[Q] = []
    with pytest.raises(notion_paths.NoText, match="no_text"):
        await notion_paths.fetch(X, _url(Q, "Notes"))
    monkeypatch.setattr(settings, "knowledge_source_sync_max_file_bytes", 10)
    with pytest.raises(notion.TooLarge, match="too_large"):
        await notion_paths.fetch(X, _url(P))


def test_a_listed_item_s_sharing_cannot_be_told() -> None:
    assert notion_paths.private_to_one(ListedItem(_url(P), None)) is None


@pytest.mark.parametrize(
    ("error", "failed"),
    [
        (notion_paths.NoText("no_text"), FetchFailure("no_text", final=True)),
        (notion.TooLarge("too_large"), FetchFailure("too_large", final=True)),
        (
            notion.RateLimited("slow down", status=429),
            FetchFailure("http_429", account_done=True, error="slow down"),
        ),
        (
            notion.CredentialRefused("revoked", status=401),
            FetchFailure("http_401", account_done=True, error="revoked"),
        ),
        (
            notion.CredentialRefused("not shared", status=403),
            FetchFailure("http_403", final=True, error="not shared"),
        ),
        (notion.VendorError("down", status=503), FetchFailure("http_503", error="down")),
        (ValueError("a time that does not parse"), None),
    ],
)
def test_a_failed_fetch_reads_as_the_listing_pass_takes_it(
    error: Exception, failed: FetchFailure | None
) -> None:
    """Fails when a page the store refused waits on, a rate limit or a refused credential
    leaves the account in use for the pass, or an error not the store's reads as one."""
    assert notion_paths.PageStoreListing.failure_of(error) == failed


@pytest.mark.asyncio
async def test_the_listing_adapter_binds_the_source_s_scope_and_the_store_s_rate(
    fake: PageStore,
) -> None:
    _people(fake)
    src = KnowledgeSource(
        org="acme",
        namespace="docs",
        name="wiki",
        kind="notion",
        source_id="5d1b7c1e-8f0a-4d63-9a51-0d1f2b3c4d5e",
        items=[{"type": "page", "id": P}],
    )
    adapter = notion_paths.listing(src, complete_enumeration=True)
    assert adapter.complete_enumeration and adapter.documented == notion.DOCUMENTED
    assert [i.address async for i in adapter.list_for(X)] == [_url(P)]
    assert adapter.item_id(_url(P)) == P and adapter.item_id("https://example.com/x") is None


def test_the_listing_functions_keep_their_signatures() -> None:
    hints = {
        f.__name__: typing.get_type_hints(f)
        for f in (
            notion_paths.list_for,
            notion_paths.lookup,
            notion_paths.private_to_one,
            notion_paths.fetch,
        )
    }
    assert hints == {
        "list_for": {
            "presenter_conn": Credential,
            "keep": Callable[[Mapping[str, Any]], bool] | None,
            "return": AsyncIterator[ListedItem],
        },
        "lookup": {"presenter_conn": Credential, "address": str, "return": bool},
        "private_to_one": {"item": ListedItem, "return": bool | None},
        "fetch": {"presenter_conn": Credential, "address": str, "return": Fetched},
    }
    assert inspect.isasyncgenfunction(notion_paths.list_for)


# -- the stored titles ---------------------------------------------------------------


def _copy(uri: str, item_id: str, title: str, tag: str, *removed: str) -> str:
    meta = f'{{"ingested_from": "{item_id}"}}'
    return (
        "INSERT INTO loom.documents (org, namespace, source_uri, title, content, tags,"
        f" metadata, version, actor, reach_removed) VALUES ('acme', 'docs', '{uri}',"
        f" '{title}', 'x', ['{tag}'], '{meta}', 1, '{SYNC_WORKER_ACTOR}', {list(removed)})"
    )


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
@pytest.mark.asyncio
async def test_the_titles_of_a_source_s_copies_are_read_by_item_id(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the titles keep the plain namespace filter: a copy the caller's label
    scope leaves out would show its title in the exposure."""
    entry = "finance#0:default_label"
    ch = LocalCH(
        ddl("documents"),
        _copy(_url(P), P, "Handbook", "src:mine"),
        _copy(_url(Q), Q, "Notes", "src:mine", entry),
        _copy(_url(R1), R1, "Elsewhere", "src:other"),
    )
    monkeypatch.setattr(label_scope, "_loader", None)
    found = await store.copy_titles("acme", "docs", "src:mine", [P, Q, R1, ROW], ch=ch)
    assert found == {P: "Handbook", Q: "Notes"}
    assert await store.copy_titles("acme", "docs", "src:mine", [], ch=ch) == {}

    async def hiding(org: str, targets: tuple[str, ...] | None) -> LabelScope:
        return LabelScope(targets=targets, unheld={"docs": (entry,)})

    monkeypatch.setattr(label_scope, "_loader", hiding)
    found = await store.copy_titles("acme", "docs", "src:mine", [P, Q, R1, ROW], ch=ch)
    assert found == {P: "Handbook"}

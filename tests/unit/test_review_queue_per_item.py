"""A collection's per-item decisions in decision.review_queue
(`server.memory.app.review_queue`): the mirror's leg is merged into the page by the key
page's order and a full leg bounds it (`merged_keys`); the leg keeps the decisions the
caller's own list admits and leaves out one no person may review, and under the kinds that
name an owner one the caller does not review (`per_item_leg`); and only a collection admin
reads how many decisions no one may review, over a view no filter of the list narrows
(`_no_reviewer_count`). The `owner_unadmitted` leg reads the mirror's owned rows from the
page's position, as many as its worklist entry counts, and is bounded where that read
stopped, so the pages reach every one. A first page reads the newest mirror rows its
per-item count covers in one leg, the count every page of the list answers, and a later
page that ends at a full leg's bound reads on from it, up to the mirror's bound. A
per-item row serves the words of the item it governs from alone: its quotes, check flags
and item, and a revision stated there."""

from __future__ import annotations

import json
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest

from server.memory.api.models_decision import DecisionReviewQueueInput
from server.memory.app import review_queue as rq
from server.memory.app.decision_review_rights import Waiting
from server.memory.app.decision_trust import CallerIds
from server.memory.domain.lineage import CheckFlag, Quote
from server.memory.store import review_queue as store
from server.memory.store.decision_proposals import Proposal
from server.memory.store.records import DecisionRecord
from tests.unit.test_review_queue import ANA, NOW, TEXT, _edge, _facts, _Queue, _quote, queued
from tests.unit.test_review_queue import _row as _queue_row
from tests.unit.test_review_queue_rows import _map

ORG = "acme"
COLLECTION = "eng"
MIRROR = "acl-" + "ef" * 12
T0 = datetime(2026, 3, 2, 9, 0, tzinfo=UTC)
CALLER = "human:cy@example.com"
IDS = CallerIds(("cy@example.com",), frozenset({"k-cy"}))


def _key(n: int, *, hours: int | None = None) -> store.QueueKey:
    """A decision of a page, newer the higher `hours` (default `n`)."""
    at = T0 + timedelta(hours=n if hours is None else hours)
    return store.QueueKey(
        f"key-{n:02d}",
        f"m-{n:02d}",
        MIRROR,
        f"chat://{n}",
        "chat",
        at,
        False,
        False,
        ("unconfirmed",),
        "worker:extractor",
    )


def _at(k: store.QueueKey) -> rq._Position:
    """The position of the key `k` in the key page's order."""
    return rq._Position(k.item_time, k.memory_key, k.memory_id)


def _leg(keys: list[store.QueueKey], bound: store.QueueKey | None = None) -> rq._Leg:
    at = _at(bound) if bound is not None else None
    return rq._Leg(MIRROR, keys, at, rq._PerItem(COLLECTION, frozenset(), frozenset()))


def _ids(keys: list[store.QueueKey]) -> list[str]:
    return [k.memory_id for k in keys]


def test_a_leg_merges_into_the_page_by_its_order() -> None:
    """Fails when the leg's rows are not placed among the namespace's by time, or the next
    position is not after the last row served while more follow."""
    rows = [_key(9), _key(7), _key(5)]
    keys, last = rq.merged_keys(rows, _leg([_key(8), _key(6)]), 3)
    assert _ids(keys) == ["m-09", "m-08", "m-07"]
    assert last is not None and (last.memory_key, last.memory_id) == ("key-07", "m-07")
    keys, last = rq.merged_keys(rows[:1], _leg([_key(8)]), 3)
    assert _ids(keys) == ["m-09", "m-08"] and last is None


def test_a_full_leg_bounds_the_page_and_resumes_after_its_last_read() -> None:
    """Fails when a namespace row older than the last row a full leg read is served, since
    an unread mirror row may come first, or when the next page does not resume after that
    row (both legs then read from it)."""
    rows = [_key(9), _key(4), _key(2)]
    bound = _key(6)
    keys, last = rq.merged_keys(rows, _leg([_key(8)], bound), 5)
    assert _ids(keys) == ["m-09", "m-08"]
    assert last is not None and last.memory_id == bound.memory_id


def test_a_page_that_ends_inside_a_full_leg_resumes_after_its_last_row() -> None:
    """Fails when a page whose limit falls inside a full leg resumes after the leg's bound,
    which would skip the leg rows the page did not serve."""
    keys, last = rq.merged_keys([_key(9)], _leg([_key(8), _key(7), _key(6)], _key(6)), 2)
    assert _ids(keys) == ["m-09", "m-08"]
    assert last is not None and last.memory_id == "m-08"


class _Mirror:
    """The reads one leg makes: the key page of the mirror, the active records, the
    caller's admission, who reviews, and the decisions whose owner the list refuses."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.page = [_key(n) for n in (5, 4, 3, 2)]
        self.own: list[store.QueueKey] = []  # the collection's own decisions
        self.admitted = {"m-05", "m-04", "m-03"}
        self.reviewing = frozenset({"m-05"})
        self.unreviewed = frozenset({"m-04"})
        self.waiting = [Waiting("key-02", "m-02", T0)]
        # Where the owned rows' read stopped, and the position it was asked to read after.
        self.stop: tuple[datetime, str, str] | None = None
        self.owned_after: Any = "unread"
        self.view: Any = None
        self.asked: dict[str, Any] = {}
        self.calls: list[str] = []
        self.judged: list[bool] = []  # whether each `reviewers` call judged no-reviewer
        self.windows: list[datetime | None] = []  # the collection's own reads' windows
        self.limits: list[int] = []  # the rows each read of the mirror's key page asked for
        mirror = self

        async def queue_keys(org: str, namespace: str, f: Any, **kw: Any) -> store.KeyPage:
            if namespace == COLLECTION:
                mirror.windows.append(f.since)
                at = kw.get("after")
                own = [k for k in mirror.own if at is None or rq._order(k) > rq._place(at)]
                return store.KeyPage(own[: kw["limit"] + 1], len(mirror.own), 0)
            assert namespace == MIRROR
            mirror.asked, mirror.view = kw, f
            mirror.limits.append(kw["limit"])
            held = (
                [k for k in mirror.page if k.memory_id in kw["unadmitted"]]
                if kw.get("unadmitted")
                else mirror.page
            )
            at = kw.get("after")
            held = [k for k in held if at is None or rq._order(k) > rq._place(at)]
            held = [k for k in held if f.since is None or k.item_time >= f.since]
            return store.KeyPage(held[: kw["limit"] + 1], len(held), 0)

        async def records_by_id(org: str, ns: str, rows: Any) -> dict[str, dict[str, Any]]:
            mirror.calls.append("records")
            return {mid: {"scope": "item", "origin_item": f"chat://{mid}"} for mid in rows}

        async def admit(org: str, collection: str, ns: str, records: Any, **kw: Any) -> set[str]:
            mirror.calls.append("admit")
            return set(records) & mirror.admitted

        async def reviewers(org: str, ns: str, items: Any, *, writes: bool, **kw: Any) -> Any:
            mirror.calls.append("reviewers")
            mirror.judged.append(kw["judge"])
            if writes:
                return frozenset(items), frozenset()
            return mirror.reviewing & set(items), mirror.unreviewed & set(items)

        async def unadmitted_owners(org: str, collection: str, ns: str, **kw: Any) -> Any:
            mirror.calls.append("unadmitted_owners")
            mirror.owned_after = kw["after"]
            return mirror.waiting, mirror.stop

        monkeypatch.setattr(rq.store, "queue_keys", queue_keys)
        monkeypatch.setattr(rq.decision_mirror, "serves_items", lambda collection: True)
        monkeypatch.setattr(rq.decision_review_rights, "records_by_id", records_by_id)
        monkeypatch.setattr(rq.decision_mirror, "admit", admit)
        monkeypatch.setattr(rq.decision_review_rights, "reviewers", reviewers)
        monkeypatch.setattr(rq.decision_review_rights, "unadmitted_owners", unadmitted_owners)


@pytest.fixture
def mirror(monkeypatch: pytest.MonkeyPatch) -> _Mirror:
    return _Mirror(monkeypatch)


async def _per_item_leg(kinds: tuple[str, ...], **kw: Any) -> rq._Leg:
    f = store.QueueFilters(
        origins=("chat",), since=None, kinds=kinds, memory_key=kw.pop("memory_key", "")
    )
    return await rq.per_item_leg(
        ORG,
        COLLECTION,
        MIRROR,
        f,
        caller=CALLER,
        ids=IDS,
        writes=kw.pop("writes", False),
        size=kw.pop("size", 10),
        after=kw.pop("after", None),
    )


async def test_the_leg_keeps_what_the_list_admits_but_a_decision_no_one_may_review(
    mirror: _Mirror,
) -> None:
    """Fails when the leg serves a decision the caller's own list refuses, or one no person
    the list admits may review outside its `memory_key` filter, or reads more rows than its
    size."""
    leg = await _per_item_leg(("unconfirmed",), size=3)
    assert _ids(leg.keys) == ["m-05", "m-03"]
    assert leg.bound is not None and leg.bound.memory_id == "m-03"
    assert mirror.asked["limit"] == 3
    assert leg.per_item.unreviewed == {"m-04"} and leg.per_item.owners_refused is None
    listed = await _per_item_leg(("unconfirmed",), memory_key="key-04")
    assert "m-04" in _ids(listed.keys)


async def test_the_owner_kinds_list_only_the_decisions_the_caller_reviews(
    mirror: _Mirror,
) -> None:
    """Fails when `owner_inactive` lists a per-item decision the caller does not review, or
    judges whether the others have a reviewer, which it lists none of; or when
    `owner_unadmitted` admits and judges again the decisions `unadmitted_owners` already
    found, rather than serving them as reviewed with their owner refused."""
    left = await _per_item_leg(("owner_inactive",))
    assert _ids(left.keys) == ["m-05"] and mirror.judged == [False]
    await _per_item_leg(("unconfirmed",))
    assert mirror.judged == [False, True]
    mirror.calls.clear()
    waiting = await _per_item_leg(("owner_unadmitted",))
    assert _ids(waiting.keys) == ["m-02"] and mirror.asked["unadmitted"] == ["m-02"]
    assert mirror.calls == ["unadmitted_owners"]
    assert waiting.per_item.reviewing == waiting.per_item.owners_refused == {"m-02"}


async def test_the_unadmitted_leg_pages_on_from_where_its_owned_read_stopped(
    mirror: _Mirror,
) -> None:
    """Fails when the `owner_unadmitted` leg does not read the owned rows from the page's
    position, or when a read that stopped at its bound, even one that found none waiting,
    does not bound the page there, so the next page could never reach the decisions past
    the first read's rows."""
    at = _at(_key(9))
    mirror.stop = (T0 + timedelta(hours=1), "key-01", "m-01")
    leg = await _per_item_leg(("owner_unadmitted",), after=at)
    assert mirror.owned_after == at and mirror.asked["after"] == at
    assert leg.bound == rq._Position(*mirror.stop)
    keys, last = rq.merged_keys([], leg, 5)
    assert _ids(keys) == ["m-02"] and last == leg.bound
    mirror.waiting, mirror.calls = [], []
    empty = await _per_item_leg(("owner_unadmitted",), after=at)
    assert empty.keys == [] and empty.bound == rq._Position(*mirror.stop)
    assert mirror.calls == ["unadmitted_owners"]  # no key page is read for none
    assert rq.merged_keys([], empty, 5) == ([], empty.bound)


async def test_only_a_collection_admin_reads_how_many_decisions_no_one_may_review(
    mirror: _Mirror, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a writer, or a caller whose grants went unread, is told how many of the
    collection's per-item decisions no one may review, or an admin is not; or when a count
    read only as far as its bound is not a floor, or a count of none is one."""
    nobody = {"m-04", "m-02"}

    async def unreviewed(org: str, ns: str, items: Any, **kw: Any) -> frozenset[str]:
        assert kw.get("for_count") is True
        return frozenset(mid for mid in items if mid in nobody)

    async def count(grants: rq._Grants | None) -> tuple[int, bool]:
        return await rq._no_reviewer_count(ORG, COLLECTION, MIRROR, grants)

    monkeypatch.setattr(rq.decision_review_rights, "unreviewed", unreviewed)
    admin = rq._Grants(True, True)
    assert await count(rq._Grants(True, False)) == (0, False)
    assert await count(None) == (0, False)
    assert mirror.view is None  # no mirror row is read for them
    assert await count(admin) == (2, False)
    # Counted over the default view at every date: no filter of the list narrows it.
    assert mirror.view == rq.default_view(since=None)
    # Four rows past a bound of three: m-02 is not read.
    monkeypatch.setattr(rq.decision_mirror, "MIRROR_FETCH_MAX", 3)
    assert await count(admin) == (1, True)
    nobody.clear()
    assert await count(admin) == (0, False)


def _as_reader(monkeypatch: pytest.MonkeyPatch) -> list[list[str]]:
    """`_waiting` lists the collection whose live mirror is MIRROR to a reader of it who
    does not write it, and serves each key it keeps as a row; returns the ids of each set
    of keys it served rows for."""

    async def item_mirror(org: str, collection: str) -> str:
        return MIRROR

    async def no_one_left(*_: Any, **__: Any) -> tuple[tuple[str, ...], bool]:
        return (), True

    async def reader(org: str, namespace: str) -> rq._Grants:
        return rq._Grants(False, False)

    served: list[list[str]] = []

    async def waiting_rows(*args: Any, **kw: Any) -> list[Any]:
        keys = args[4]
        served.append(_ids(keys))
        return [SimpleNamespace(memory_id=k.memory_id) for k in keys]

    monkeypatch.setattr(rq.decision_mirror, "item_mirror", item_mirror)
    monkeypatch.setattr(rq, "departed_owner_tags", no_one_left)
    monkeypatch.setattr(rq, "_grants", reader)
    monkeypatch.setattr(rq, "_waiting_rows", waiting_rows)
    return served


async def test_an_empty_windowed_page_counts_the_older_per_item_decisions(
    mirror: _Mirror, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a windowed first page that holds nothing answers `older_total` 0 though
    per-item decisions wait outside the window, as on a collection whose decisions all
    come from private items: the list then never offers the older dates. The count is
    what the leg admits at any date, the namespace's own decisions beside it."""
    _as_reader(monkeypatch)
    monkeypatch.setattr(rq, "utc_now", lambda: T0 + timedelta(days=30))
    inp = DecisionReviewQueueInput(org=ORG, namespace=COLLECTION, window_days=7)
    page = await rq._waiting(inp, CALLER, IDS, None)
    # m-05 and m-03: admitted and reviewed; m-04 has no reviewer, m-02 is not admitted.
    assert (page.rows, page.total, page.older_total) == ([], 0, 2)
    assert mirror.windows[0] is not None and mirror.windows[1:] == [None]
    assert mirror.view.since is None


async def test_an_empty_first_page_of_an_undated_kind_counts_nothing_older(
    mirror: _Mirror, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when an empty windowed first page of `owner_unadmitted` reads the owned rows
    again to count older decisions: the kind lists every date, so none is older."""
    _as_reader(monkeypatch)
    mirror.waiting = []
    inp = DecisionReviewQueueInput(org=ORG, namespace=COLLECTION, kind="owner_unadmitted")
    page = await rq._waiting(inp, CALLER, IDS, None)
    assert (page.rows, page.older_total, page.last) == ([], 0, None)
    assert mirror.calls == ["unadmitted_owners"]


def _later() -> Any:
    """A later page's position, before every row a case holds, with the count its cursor
    carries."""
    return rq._Resume(rq._Position(T0 + timedelta(hours=10_000), "", ""), rq._ItemCount())


async def test_a_first_page_reads_the_newest_rows_its_count_covers_in_one_leg(
    mirror: _Mirror, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a first page reads its mirror rows in another read than the one its
    per-item count covers, the newest `decision_mirror.MIRROR_FETCH_MAX` of the view, or
    hands the next page another position than after the last row that read."""
    served = _as_reader(monkeypatch)
    mirror.page = [_key(n) for n in range(1_100, 0, -1)]
    mirror.admitted = set()
    inp = DecisionReviewQueueInput(org=ORG, namespace=COLLECTION, window_days=0, limit=20)
    page = await rq._waiting(inp, CALLER, IDS, None)
    assert served == [] and page.rows == []
    assert mirror.limits == [rq.decision_mirror.MIRROR_FETCH_MAX]
    assert page.last == _at(mirror.page[999])


async def test_a_later_page_whose_full_leg_admits_nothing_reads_on_from_its_bound(
    mirror: _Mirror, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a later page whose first full leg the caller's lists refuse whole answers
    no row and a next page while admitted decisions follow, which both clients show as a
    list with nothing waiting, or when it reads on from anywhere but that leg's bound, or
    by other sizes than `decision_mirror.read_on_size`."""
    served = _as_reader(monkeypatch)
    mirror.page = [_key(n) for n in range(100, 0, -1)]
    mirror.admitted = {"m-10", "m-09"}
    mirror.reviewing = mirror.unreviewed = frozenset()
    inp = DecisionReviewQueueInput(org=ORG, namespace=COLLECTION, window_days=0, limit=20)
    page = await rq._waiting(inp, CALLER, IDS, _later())
    assert served == [["m-10", "m-09"]] and page.last is None
    # The leg of twice the limit, then three times as many rows from its bound.
    assert mirror.limits == [40, 120]
    assert mirror.asked["after"] == _at(mirror.page[39])


async def test_a_later_page_reads_on_no_further_than_the_mirror_bound(
    mirror: _Mirror, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a page whose legs admit nothing reads more than
    `decision_mirror.MIRROR_FETCH_MAX` mirror rows, takes more than three reads on to get
    there, or does not hand the next page the position after the last row it read."""
    served = _as_reader(monkeypatch)
    mirror.page = [_key(n) for n in range(1_100, 0, -1)]
    mirror.admitted = set()
    inp = DecisionReviewQueueInput(org=ORG, namespace=COLLECTION, window_days=0, limit=20)
    page = await rq._waiting(inp, CALLER, IDS, _later())
    assert served == [] and page.rows == []
    assert mirror.limits == [40, 120, 480, 360]
    assert page.last == _at(mirror.page[999])


def _own(hours: int) -> store.QueueKey:
    """A decision of the collection itself, said `hours` after T0."""
    return _key(hours)._replace(
        memory_key=f"own-{hours:02d}", memory_id=f"o-{hours:02d}", doc_namespace=COLLECTION
    )


async def _reader_page(
    mirror: _Mirror, monkeypatch: pytest.MonkeyPatch, *, limit: int, later: bool
) -> tuple[list[str], rq._Position | None]:
    """The ids of the page `_waiting` serves a reader of the collection, in its order, and
    its next page's position: the first page, or with `later` a page from a position
    before every row."""
    _as_reader(monkeypatch)
    inp = DecisionReviewQueueInput(org=ORG, namespace=COLLECTION, window_days=0, limit=limit)
    page = await rq._waiting(inp, CALLER, IDS, _later() if later else None)
    return [r.memory_id for r in page.rows], page.last


@pytest.mark.parametrize("later", [False, True])
@pytest.mark.parametrize("refused", [0, 7, 30])
async def test_the_rows_a_page_serves_and_where_it_ends_depend_on_no_refused_row(
    mirror: _Mirror, monkeypatch: pytest.MonkeyPatch, refused: int, later: bool
) -> None:
    """Fails when mirror rows the caller's lists refuse cut the collection's own rows from
    a page, or set where the next page starts: with one own row newer than them and two
    older, the page holds all three and no next page, however many refused rows a full
    leg reads."""
    mirror.own = [_own(50), _own(20), _own(10)]
    mirror.page = [_key(n) for n in range(40, 40 - refused, -1)]
    mirror.admitted = set()
    rows, last = await _reader_page(mirror, monkeypatch, limit=3, later=later)
    assert (rows, last) == (["o-50", "o-20", "o-10"], None)


@pytest.mark.parametrize("later", [False, True])
@pytest.mark.parametrize("refused", [0, 5, 30])
async def test_a_full_page_ends_at_its_last_row_and_names_a_next_page_by_readable_rows(
    mirror: _Mirror, monkeypatch: pytest.MonkeyPatch, refused: int, later: bool
) -> None:
    """Fails when a page whose full leg ends in refused rows resumes after one of them
    rather than after the last row it served, or names a next page that refused rows
    alone would fill: it does only while a row the caller is served follows."""
    mirror.own = [_own(50)]
    admitted = _key(45)
    mirror.page = [admitted, *(_key(n) for n in range(44, 44 - refused, -1))]
    mirror.admitted = {admitted.memory_id}
    mirror.reviewing = mirror.unreviewed = frozenset()
    rows, last = await _reader_page(mirror, monkeypatch, limit=2, later=later)
    assert (rows, last) == (["o-50", "m-45"], None)
    mirror.own.append(_own(5))
    rows, last = await _reader_page(mirror, monkeypatch, limit=2, later=later)
    assert (rows, last) == (["o-50", "m-45"], _at(admitted))


@pytest.mark.parametrize("refused", [0, 24])
async def test_refused_rows_that_fill_a_leg_change_neither_the_page_nor_its_count(
    mirror: _Mirror, monkeypatch: pytest.MonkeyPatch, refused: int
) -> None:
    """Fails when, with a limit of 10 (a later page's leg reads 20 mirror rows), the 25
    mirror decisions newer than the collection's own, the newest of them alone admitted,
    cut the collection's own decisions from a first or a later page, end it at a refused
    row, or move `total`: each page serves that decision and the 9 newest own ones, names
    a next page after the 9th, and counts 13, as with no refused decision."""
    _as_reader(monkeypatch)
    mirror.own = [_own(n) for n in range(12, 0, -1)]
    mirror.page = [_key(n) for n in range(50, 49 - refused, -1)]
    mirror.admitted = {"m-50"}
    mirror.reviewing = mirror.unreviewed = frozenset()
    inp = DecisionReviewQueueInput(org=ORG, namespace=COLLECTION, window_days=0, limit=10)
    served = ["m-50", *(f"o-{n:02d}" for n in range(12, 3, -1))]
    first = await rq._waiting(inp, CALLER, IDS, None)
    assert ([r.memory_id for r in first.rows], first.last) == (served, _at(_own(4)))
    assert (first.total, first.counted) == (13, rq._ItemCount(1, 0, False))
    later = await rq._waiting(inp, CALLER, IDS, rq._Resume(_later().at, first.counted))
    assert ([r.memory_id for r in later.rows], later.last) == (served, _at(_own(4)))
    assert (later.total, later.participant_items) == (13, 0)


@pytest.mark.parametrize("order", ["AAAAAA", "ARRRAAAAA", "AAARAAA"])
async def test_the_per_item_count_is_the_same_on_every_page_whatever_refused_rows_it_read(
    mirror: _Mirror, monkeypatch: pytest.MonkeyPatch, order: str
) -> None:
    """Fails when `total` counts the per-item decisions only as far as a page read, so
    where refused rows fall moves it (with a limit of 2: 4, 1 and 3 for six admitted
    decisions), or when a later page answers another count than its first page did."""
    _as_reader(monkeypatch)
    mirror.page = [_key(n) for n in range(len(order), 0, -1)]
    mirror.admitted = {k.memory_id for k, c in zip(mirror.page, order, strict=True) if c == "A"}
    mirror.reviewing = mirror.unreviewed = frozenset()
    inp = DecisionReviewQueueInput(org=ORG, namespace=COLLECTION, window_days=0, limit=2)
    first = await rq._waiting(inp, CALLER, IDS, None)
    assert (first.total, first.participant_items) == (6, 0)
    assert not first.counted.capped and first.last is not None
    later = await rq._waiting(inp, CALLER, IDS, rq._Resume(first.last, first.counted))
    assert (later.total, later.participant_items, later.counted) == (6, 0, first.counted)
    assert later.last is not None and later.last != first.last


async def test_a_per_item_count_past_the_mirror_bound_is_capped_once_it_counted_one(
    mirror: _Mirror, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the per-item part of `total`, which counts the newest
    `decision_mirror.MIRROR_FETCH_MAX` mirror rows, answers as exact when more follow and
    it counted one, or capped to a caller it counted none for, who would learn of rows
    their items' lists refuse them."""
    _as_reader(monkeypatch)
    monkeypatch.setattr(rq.decision_mirror, "MIRROR_FETCH_MAX", 3)
    mirror.page = [_key(n) for n in range(5, 0, -1)]
    mirror.admitted = {"m-05", "m-01"}
    mirror.reviewing = mirror.unreviewed = frozenset()
    inp = DecisionReviewQueueInput(org=ORG, namespace=COLLECTION, window_days=0, limit=1)
    page = await rq._waiting(inp, CALLER, IDS, None)
    assert page.total == 1 and page.counted == rq._ItemCount(1, 0, True)
    mirror.admitted = {"m-01"}
    page = await rq._waiting(inp, CALLER, IDS, None)
    assert page.total == 0 and page.counted == rq._ItemCount(0, 0, False)


def test_reading_on_keeps_the_review_rights_of_every_read() -> None:
    """Fails when a leg read on drops who reviews, or who no one may review among, the
    rows its first read found: those rows are then served with every action refused, or
    listed though no person may review them."""
    first = rq._Leg(
        MIRROR,
        [_key(8)],
        _at(_key(7)),
        rq._PerItem(COLLECTION, frozenset({"m-08"}), frozenset({"m-07"})),
    )
    more = rq._Leg(
        MIRROR, [_key(5)], None, rq._PerItem(COLLECTION, frozenset({"m-05"}), frozenset({"m-04"}))
    )
    both = rq._read_on(first, more)
    assert (_ids(both.keys), both.bound) == (["m-08", "m-05"], None)
    assert both.per_item.reviewing == {"m-08", "m-05"}
    assert both.per_item.unreviewed == {"m-07", "m-04"}


async def test_an_owner_unadmitted_page_reads_the_owned_rows_its_entry_counts(
    mirror: _Mirror, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when an `owner_unadmitted` page whose newest owned rows all hold an owner the
    list admits lists none of the older decisions whose owner it refuses, though the
    worklist entry, which reads `decision_mirror.MIRROR_FETCH_MAX` owned rows, counts
    them; or when it pages on from anywhere but its last row."""
    served = _as_reader(monkeypatch)
    owned = mirror.page = [_key(n) for n in range(100, 0, -1)]
    # The newest 40 owned rows, a leg of twice the limit, hold an owner the list admits.
    refused = owned[40:]

    async def unadmitted_owners(
        org: str, collection: str, ns: str, *, limit: int, after: Any, **kw: Any
    ) -> Any:
        mirror.calls.append("unadmitted_owners")
        rows = [k for k in owned if after is None or rq._order(k) > rq._place(after)]
        stop = tuple(_at(rows[limit - 1])) if len(rows) > limit else None
        found = [
            Waiting(k.memory_key, k.memory_id, k.item_time) for k in rows[:limit] if k in refused
        ]
        return found, stop

    monkeypatch.setattr(rq.decision_review_rights, "unadmitted_owners", unadmitted_owners)
    inp = DecisionReviewQueueInput(
        org=ORG, namespace=COLLECTION, kind="owner_unadmitted", window_days=0, limit=20
    )
    page = await rq._waiting(inp, CALLER, IDS, None)
    assert served == [_ids(refused[:20])] and page.last == _at(refused[19])
    assert mirror.calls == ["unadmitted_owners"]


async def test_the_worklist_count_past_the_mirror_bound_is_capped_once_it_counted_a_decision(
    mirror: _Mirror, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the `discussion_decision` count, whose per-item part reads at most
    `decision_mirror.MIRROR_FETCH_MAX` mirror rows, answers as exact when more follow and
    it counted a per-item decision; or answers capped to a caller it counted none for, who
    would learn of rows their items' lists refuse them."""
    from server.memory.app import worklist as worklist_app
    from server.memory.domain.worklist import Caller

    async def item_mirror(org: str, collection: str) -> str:
        return MIRROR

    async def ready() -> bool:
        return True

    async def caller_ids(org: str, actor: str) -> CallerIds:
        return IDS

    monkeypatch.setattr(rq.decision_mirror, "MIRROR_FETCH_MAX", 3)
    monkeypatch.setattr(rq.decision_mirror, "item_mirror", item_mirror)
    monkeypatch.setattr(worklist_app, "review_fleet_ready", ready)
    monkeypatch.setattr(worklist_app, "caller_ids", caller_ids)
    monkeypatch.setattr(worklist_app, "deciding_actor", lambda: CALLER)
    monkeypatch.setattr(worklist_app, "utc_now", lambda: T0 + timedelta(days=1))
    reader = Caller("viewer", "cy@example.com")
    # Four mirror rows past a bound of three: m-05 and m-03 are counted, m-04 has no
    # reviewer and m-02 is past the bound.
    assert await worklist_app._discussion_decisions(ORG, COLLECTION, 0, reader) == (2, True, [])
    mirror.admitted = set()
    assert await worklist_app._discussion_decisions(ORG, COLLECTION, 0, reader) == (0, False, [])
    mirror.admitted, mirror.page = {"m-05", "m-03"}, mirror.page[:3]
    assert await worklist_app._discussion_decisions(ORG, COLLECTION, 0, reader) == (2, False, [])


# The items of MIRROR a per-item decision is governed from and another of the same list
# origin, whose list did not admit the caller.
GOVERNING = "chat://c1/t1#s1"
SIBLING = "chat://c1/t2#s1"


@pytest.fixture
def queue(monkeypatch: pytest.MonkeyPatch) -> Iterator[_Queue]:
    yield from queued(monkeypatch)


def _per_item_decision(queue: _Queue, said_in: str) -> store.QueueKey:
    """A per-item decision of MIRROR governed from GOVERNING whose speaking edge, with a
    check flag on its quote and two quotes, quotes the item `said_in`, as does its pending
    revision; each item's facts, turn map and text are at hand. Returns its page key."""
    row = _queue_row(1, namespace=MIRROR)
    flag = CheckFlag("name", "Friday", "quote", 0, 28, 34, None, None, "Monday")
    quotes = (_quote(), _quote("Ana Ruiz: Agreed, Friday it is.", turn_id=2))
    edge = _edge(row, doc_namespace=MIRROR, source_uri=said_in, check_flags=(flag,), quotes=quotes)
    queue.heads[str(row.memory_id)] = row
    queue.edges[edge.key] = [edge]
    for uri in (GOVERNING, SIBLING):
        queue.facts[(MIRROR, uri)] = _facts(uri)
        queue.maps[(MIRROR, uri, 2)] = _map()
        queue.texts[(MIRROR, uri, 2)] = TEXT
    record = {"outcome": "Ship on Friday", "scope": "item", "origin_item": GOVERNING}
    queue.decisions.append(
        DecisionRecord(
            row.memory_key,
            json.dumps(record),
            NOW - timedelta(days=3),
            False,
            "rec-1",
            (row.agent, row.user_id, row.session_id),
        )
    )
    queue.proposals[row.memory_key] = [
        Proposal(
            key=edge.key,
            proposal_id="p1",
            base_record_id="rec-1",
            record_json=json.dumps({"outcome": "Ship on Monday"}),
            source_class="derived",
            said_at=NOW - timedelta(days=1),
            doc_namespace=MIRROR,
            source_uri=said_in,
            doc_user_id="-",
            quotes=(Quote("ship on monday", None, "", None, None, None, ""),),
            state="pending",
            decided_by="",
            decided_at=None,
            created_at=NOW - timedelta(days=1),
            version=2,
        )
    ]
    assert edge.item_time is not None
    return store.QueueKey(
        row.memory_key,
        str(row.memory_id),
        MIRROR,
        said_in,
        "meeting",
        edge.item_time,
        True,
        False,
        ("unconfirmed",),
        row.agent,
    )


@pytest.mark.parametrize("said_in", [GOVERNING, SIBLING])
async def test_a_per_item_row_serves_the_words_of_the_item_it_governs_from_alone(
    queue: _Queue, said_in: str
) -> None:
    """Fails when a per-item decision whose speaking edge and pending revision come from
    another item of its list origin serves that item's quotes, check flags, turns, title,
    link or address, or the revision's source, quotes or changed text, to a caller its own
    item's list admits; or withholds them when they come from the item it governs from."""
    key = _per_item_decision(queue, said_in)
    inp = DecisionReviewQueueInput(org="o", namespace=COLLECTION, include_quotes=True)
    per_item = rq._PerItem(COLLECTION, frozenset(), frozenset(), frozenset())
    (row,) = await rq._waiting_rows(
        inp,
        f"human:{ANA}",
        CallerIds((ANA,)),
        frozenset(),
        [key],
        namespace=MIRROR,
        per_item=per_item,
    )
    assert (row.namespace, row.access) == (COLLECTION, "per_item")
    rev = row.proposed_revision
    assert rev is not None and [c.field for c in rev.changes] == ["outcome"]
    if said_in == GOVERNING:
        assert row.quote is not None and row.quote.text == _quote().text
        assert (row.more_quotes_count, len(row.more_quotes), len(row.check_flags)) == (1, 1, 1)
        assert (row.item.title, row.item.source_uri) == ("Weekly planning", GOVERNING)
        assert f"turn_maps {MIRROR}" in queue.calls
        assert (rev.source.title, rev.quotes[0].text) == ("Weekly planning", "ship on monday")
        assert rev.changes[0].proposed == "Ship on Monday"
        return
    assert row.quote is None and row.check_flags == []
    assert (row.more_quotes_count, row.more_quotes) == (0, [])
    assert (row.item.title, row.item.source_uri, row.item.link) == ("", "", "")
    assert row.item.source_name == "" and row.item.item_time is not None
    assert f"turn_maps {MIRROR}" not in queue.calls
    assert (rev.source.title, rev.source.link, rev.source.origin) == ("", "", "meeting")
    assert [(q.text, q.said_at) for q in rev.quotes] == [("", None)]
    assert (rev.changes[0].current, rev.changes[0].proposed) == ("", "")


@pytest.mark.parametrize("left", [True, False])
@pytest.mark.parametrize("sensitivity", ["high", "medium"])
async def test_a_high_per_item_decision_whose_owner_left_is_named_by_its_items_list(
    queue: _Queue, monkeypatch: pytest.MonkeyPatch, sensitivity: str, left: bool
) -> None:
    """A per-item decision the caller reviews, whose item's list refuses its owner.
    `owner_inactive` names no `high` one, and `owner_unadmitted` names a `high` one by
    its item's list whether or not its owner left. Fails when the row of a `high`
    decision loses `owner_unadmitted` once its owner left or names `owner_inactive`, or
    when one of another class whose owner left names anything but `owner_inactive` of the
    two, or loses `owner_unadmitted` while its owner stays."""
    tag = "decision:owner:k1"

    async def inactive_keys(org: str) -> Any:
        return SimpleNamespace(owner_tags={tag if left else "decision:owner:k2": 1})

    monkeypatch.setattr(rq.decision_owners, "inactive_keys", inactive_keys)
    key = _per_item_decision(queue, GOVERNING)
    head = queue.heads[key.memory_id]
    queue.heads[key.memory_id] = head.model_copy(update={"tags": [tag], "sensitivity": sensitivity})
    reviewed = frozenset({key.memory_id})
    (row,) = await rq._waiting_rows(
        DecisionReviewQueueInput(org="o", namespace=COLLECTION),
        f"human:{ANA}",
        CallerIds((ANA,)),
        frozenset(),
        [key],
        namespace=MIRROR,
        per_item=rq._PerItem(COLLECTION, reviewed, frozenset(), reviewed),
    )
    assert row.sensitivity == sensitivity
    inactive = left and sensitivity != "high"
    assert ("owner_inactive" in row.kinds, "owner_unadmitted" in row.kinds) == (
        inactive,
        not inactive,
    )

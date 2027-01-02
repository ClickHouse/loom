"""The fold of a collection's per-item decisions into a listing
(`server.memory.app.decision_mirror.fold`): merged by the listing's order before its
limit, a refused decision never served or counted, a page that reaches past a full mirror
leg, or that ends the collection short of it, reading on (`reads_on`), so paging reaches
every admitted decision once, and a page that refused decisions change in no way its
caller reads."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

import pytest

from server.core import request_work
from server.core.diagnostics import private_work
from server.memory.app import decision_mirror
from server.memory.app.decision_mirror import fold

T0 = datetime(2026, 12, 1)
# The read plan a leg was checked under: only such a leg reads on.
_PLAN: Any = object()
# Every other row of `range(1, 40, 2)` refused, so any two rows in a row hold an admitted one.
_ALTERNATE = frozenset(range(3, 40, 4))


@dataclass(frozen=True)
class Row:
    name: str
    at: datetime
    open: bool = True


def _rows(prefix: str, minutes: list[int], refused: frozenset[int] = frozenset()) -> list[Row]:
    """Rows newest first, each `minutes` after T0."""
    return [
        Row(f"{prefix}{m}", T0 + timedelta(minutes=m), m not in refused)
        for m in sorted(minutes, reverse=True)
    ]


def _fold(
    collection: list[Row], mirror: list[Row], limit: int, size: int
) -> decision_mirror.Folded[Row]:
    """One page as a listing reads it: `limit + 1` collection rows and `size` mirror rows
    from each leg's position."""
    return fold(collection[: limit + 1], mirror[:size], lambda r: r.open, limit, lambda r: r.at)


def test_merges_by_order_before_the_limit() -> None:
    """Fails when the mirror's rows are not merged newest first with the collection's, or
    a refused row is served or fills the page."""
    page = _fold(_rows("c", [1, 3, 5]), _rows("m", [2, 4, 6], refused=frozenset({4})), 3, 10)
    assert [r.name for r in page.rows] == ["m6", "c5", "c3"]
    assert page.per_item == frozenset({0})
    # The refused m4 sorts before c3 and is read past, never served.
    assert (page.collection_read, page.mirror_read, page.more) == (2, 2, True)


def test_a_page_that_reaches_past_a_full_leg_reads_on_whatever_it_admits() -> None:
    """Fails when a page reaches past a full leg that holds an admitted row without reading
    on, which an unread mirror row might precede, or is cut at the leg's last row, a
    refused one: the page would then be short, or say more follow, by the refused rows the
    leg read."""
    collection = _rows("c", [1, 2, 3])
    mirror = _rows("m", [10, 9, 8, 7, 6], refused=frozenset({10, 8, 7}))
    page = _page(collection, mirror, 3, 2)
    assert [r.name for r in page.rows] == ["m9", "m6", "c3"] and page.more
    assert (page.collection_read, page.mirror_read) == (1, 5)
    first = _fold(collection, mirror, 3, 2)
    assert [r.name for r in first.rows] == ["m9", "c3", "c2"] and first.past_leg
    assert decision_mirror.reads_on(
        decision_mirror.Leg(mirror[:2], True, frozenset({"m9"}), _PLAN), first
    )


def test_a_full_leg_of_refused_rows_alone_sets_no_bound() -> None:
    """Fails when a full leg of refused rows cuts the page or says more follow: a caller
    admitted to none would learn from the page how many decisions it cannot read match
    its filters."""
    collection = _rows("c", [1, 2, 3])
    mirror = _rows("m", [10, 9, 8, 7], refused=frozenset({10, 9, 8, 7}))
    page = _fold(collection, mirror, 3, 2)
    assert [r.name for r in page.rows] == ["c3", "c2", "c1"] and not page.more
    assert (page.collection_read, page.mirror_read) == (3, 2)


def _page(
    collection: list[Row], mirror: list[Row], limit: int, size: int
) -> decision_mirror.Folded[Row]:
    """One page as a listing serves it: `_fold`, its leg read on as a listing reads it on
    (`reads_on`, by `read_on_size` rows each time, to `MIRROR_FETCH_MAX` in all)."""
    taken = size
    while True:
        read = mirror[:taken]
        admitted = frozenset(r.name for r in read if r.open)
        leg = decision_mirror.Leg(read, len(mirror) > taken, admitted, _PLAN)
        page = _fold(collection, mirror, limit, taken)
        if not decision_mirror.reads_on(leg, page):
            return page
        taken += decision_mirror.read_on_size(taken)


def _pages(collection: list[Row], mirror: list[Row], limit: int, size: int) -> list[Any]:
    """Each page of a pager that follows both legs' positions until no more follow: its
    rows, the collection rows it read and whether more follow."""
    pages: list[Any] = []
    c_at = m_at = 0
    for _ in range(200):
        page = _page(collection[c_at:], mirror[m_at:], limit, size)
        pages.append(([r.name for r in page.rows], page.collection_read, page.more))
        c_at += page.collection_read
        m_at += page.mirror_read
        if not page.more:
            return pages
    raise AssertionError("paging did not end")


# The odd minutes but 5, 17 and 29 refused: full legs of refused rows alone between them.
_BEHIND = frozenset(set(range(1, 40, 2)) - {5, 17, 29})


@pytest.mark.parametrize(
    ("size", "refused"),
    [
        (1, frozenset()),
        (2, _ALTERNATE),
        (5, _ALTERNATE),
        (100, _ALTERNATE),
        (1, _BEHIND),
        (2, _BEHIND),
        (5, _BEHIND),
        (100, _BEHIND),
    ],
)
def test_paging_reaches_every_admitted_row_once_in_order(
    size: int, refused: frozenset[int]
) -> None:
    """Fails when paging by both legs' positions serves an admitted row twice, out of order
    or never, or a refused one at all: a page that reaches past a full leg reads on,
    whatever the leg admits, so no mirror row it did not read sorts before its last row."""
    collection = _rows("c", list(range(0, 40, 3)))
    mirror = _rows("m", list(range(1, 40, 2)), refused=refused)
    seen = [name for rows, _, _ in _pages(collection, mirror, 4, size) for name in rows]
    want = sorted([r for r in collection + mirror if r.open], key=lambda r: r.at, reverse=True)
    assert seen == [r.name for r in want]


def test_an_admitted_row_past_the_cap_comes_late_or_on_no_page(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a page reads on past `MIRROR_FETCH_MAX` mirror rows, or an admitted row
    behind more refused ones than that is served twice, or before the collection row its
    page served instead: it comes after older collection rows, or on no page once the
    collection's rows end first. Below the cap it comes in its place."""
    mirror = _rows("m", list(range(1, 21)), refused=frozenset(range(1, 21)) - {10})
    collection = _rows("c", [0, 5, 15])
    assert [rows for rows, _, _ in _pages(collection, mirror, 1, 2)] == [
        ["c15"],
        ["m10"],
        ["c5"],
        ["c0"],
    ]
    monkeypatch.setattr(decision_mirror, "MIRROR_FETCH_MAX", 4)
    assert [rows for rows, _, _ in _pages(collection, mirror, 1, 2)] == [
        ["c15"],
        ["c5"],
        ["m10"],
        ["c0"],
    ]
    assert [rows for rows, _, _ in _pages(_rows("c", [0, 15]), mirror, 1, 2)] == [
        ["c15"],
        ["c0"],
    ]


def test_a_page_whose_first_read_is_at_the_cap_reads_no_further(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a page whose first read is already `MIRROR_FETCH_MAX` mirror rows (a
    listing whose `limit` is half the cap or more) reads on, or serves an admitted row
    past the cap before the collection row its page served instead. Past the first cap
    rows a page reads, those the caller cannot read included, an admitted row comes after
    older collection rows; below the cap, or with the refused row gone, in its place."""
    collection = _rows("c", [1, 2, 3])
    mirror = _rows("m", [16, 17, 18, 19, 20], refused=frozenset({18}))
    admitted_only = [r for r in mirror if r.open]
    in_place = [["m20", "m19", "m17", "m16"], ["c3", "c2", "c1"]]
    assert [rows for rows, _, _ in _pages(collection, mirror, 4, 4)] == in_place
    monkeypatch.setattr(decision_mirror, "MIRROR_FETCH_MAX", 4)
    first = _fold(collection, mirror, 4, 4)
    leg = decision_mirror.Leg(mirror[:4], True, frozenset({"m20", "m19", "m17"}), _PLAN)
    assert first.past_leg and not decision_mirror.reads_on(leg, first)
    assert [rows for rows, _, _ in _pages(collection, mirror, 4, 4)] == [
        ["m20", "m19", "m17", "c3"],
        ["m16", "c2", "c1"],
    ]
    assert [rows for rows, _, _ in _pages(collection, admitted_only, 4, 4)] == in_place


def test_a_page_that_ends_the_collection_reads_on_past_refused_rows_it_did_not_take() -> None:
    """Fails when the page that serves the collection's last row says no more follow while
    an admitted row sits behind a full leg of refused rows older than that row, which the
    page did not take: paging would end without it."""
    mirror = _rows("m", [1, 2, 3], refused=frozenset({2, 3}))
    pages = _pages(_rows("c", [10]), mirror, 1, 2)
    assert [rows for rows, _, _ in pages] == [["c10"], ["m1"]]
    # With no admitted row behind them, the page is the one of a collection without them.
    refused = _rows("m", [1, 2, 3], refused=frozenset({1, 2, 3}))
    assert _pages(_rows("c", [10]), refused, 1, 2) == _pages(_rows("c", [10]), [], 1, 2)


@pytest.mark.parametrize("limit", [1, 2, 4, 9])
@pytest.mark.parametrize("size", [1, 2, 5])
def test_a_caller_admitted_to_none_pages_as_through_a_collection_without_them(
    limit: int, size: int
) -> None:
    """Fails when decisions the caller is refused change any page it reads, its rows, how
    many collection rows it read or whether more follow: by varying `limit` it could count
    how many of them match its filters."""
    collection = _rows("c", list(range(0, 40, 3)))
    mirror = _rows("m", list(range(1, 60)), refused=frozenset(range(1, 60)))
    assert _pages(collection, mirror, limit, size) == _pages(collection, [], limit, size)


# A few admitted rows among many refused ones, in every place a leg can end.
_FEW = frozenset(range(1, 60)) - {7, 30, 31, 45}


@pytest.mark.parametrize("limit", [1, 2, 4, 9])
@pytest.mark.parametrize("size", [1, 2, 5])
def test_a_caller_admitted_to_some_pages_as_through_a_mirror_without_the_refused_ones(
    limit: int, size: int
) -> None:
    """Fails when decisions the caller is refused change any page of a caller admitted to
    others, its rows, how many collection rows it read or whether more follow: a page cut
    at a refused row that ended a full leg would be short by the refused rows the leg
    read, and by varying `limit` the caller could narrow when a refused one was made."""
    collection = _rows("c", list(range(0, 40, 3)))
    mirror = _rows("m", list(range(1, 60)), refused=_FEW)
    admitted = [r for r in mirror if r.open]
    assert _pages(collection, mirror, limit, size) == _pages(collection, admitted, limit, size)


def test_the_leg_is_bounded() -> None:
    """Fails when a page reads more than twice its limit, or past the cap, of the mirror."""
    assert decision_mirror.leg_size(50) == 100
    assert decision_mirror.leg_size(1000) == decision_mirror.MIRROR_FETCH_MAX


def test_a_page_reads_on_three_times_at_most_and_only_under_a_plan() -> None:
    """Fails when a page of any leg takes more than three reads on to reach
    `MIRROR_FETCH_MAX`, each a mirror read, a records read and an admission check, or reads
    past it; or when a leg read under no plan reads on, which would read nothing and leave
    the page reading on for ever."""
    for size in range(1, decision_mirror.MIRROR_FETCH_MAX):
        taken, reads = size, 0
        while taken < decision_mirror.MIRROR_FETCH_MAX:
            taken += decision_mirror.read_on_size(taken)
            reads += 1
        assert (taken, reads <= 3) == (decision_mirror.MIRROR_FETCH_MAX, True), size
    refused = _rows("m", [3, 2, 1], refused=frozenset({3, 2, 1}))
    page = _fold([], refused, 1, 2)
    assert decision_mirror.reads_on(
        decision_mirror.Leg(refused[:2], True, frozenset(), _PLAN), page
    )
    assert not decision_mirror.reads_on(decision_mirror.Leg(refused[:2], True, frozenset()), page)


@pytest.mark.parametrize("mirror", ["", "acl-0123456789abcdef01234567"])
async def test_a_read_that_finds_a_mirror_holds_its_store_parts_back(
    monkeypatch: pytest.MonkeyPatch, mirror: str
) -> None:
    """Fails when a read that looks for per-item decisions in a live mirror leaves its
    store parts in the answer, or when one of a collection with no mirror loses them."""

    async def ready() -> bool:
        return True

    async def one(org: str, collection: str) -> str:
        return mirror

    async def several(org: str, collections: list[str]) -> dict[str, str]:
        return dict.fromkeys(collections, mirror) if mirror else {}

    monkeypatch.setattr(decision_mirror.decision_gates, "per_item_ready", ready)
    monkeypatch.setattr(decision_mirror.mirrors, "single_live_mirror", one)
    monkeypatch.setattr(decision_mirror.mirrors, "single_live_mirrors", several)
    try:
        request_work.begin()
        with private_work():
            await decision_mirror.item_mirror("o", "eng")
            await decision_mirror.item_mirrors("o", ["eng"])
        assert not request_work.store_parts_withheld()
        request_work.begin()
        assert await decision_mirror.item_mirror("o", "eng") == mirror
        assert request_work.store_parts_withheld() == bool(mirror)
        request_work.begin()
        assert await decision_mirror.item_mirrors("o", ["eng"]) == (
            {"eng": mirror} if mirror else {}
        )
        assert request_work.store_parts_withheld() == bool(mirror)
    finally:
        request_work._current.set(None)

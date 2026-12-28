"""Labelled outputs → Disclosures (`labelled_list._disclosures`): the audit rows name no
item, so each row's items are read through the item set it names and listed only for a
caller every item's list admits, else counted by source; a page stops before the row that
would take its items past `DISCLOSED_ITEMS_PAGE`; a page whose item sources cannot be read
is served untitled and noted."""

from __future__ import annotations

import asyncio
from collections.abc import Iterable
from datetime import UTC, datetime
from typing import Any

import pytest

from server.core.label_scope import ItemRef
from server.knowledge.app.item_check import ItemSource
from server.memory.api.models_declassify import GovernanceLabelledListInput
from server.memory.app import disclosure, labelled_list
from server.memory.store.declassify import Disclosed
from server.observability import degradations

P = ItemRef("kb-docs", "https://wiki.acme.example/p")
Q = ItemRef("kb-docs", "https://wiki.acme.example/q")
SETS = {41: (P, Q), 42: (P,)}
AT = datetime(2026, 12, 1, tzinfo=UTC)


def _row(memory_id: str, item_set: int, item_count: int) -> Disclosed:
    return Disclosed(
        ts=AT,
        actor="ses:s-1",
        op="memory.update_by_id",
        memory_id=memory_id,
        from_memory_id=f"from-{memory_id}",
        person="ana@acme.example",
        item_count=item_count,
        item_set=item_set,
        row_hash=memory_id,
    )


@pytest.fixture
def listed(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """The audit rows a page reads (`rows`), the items the caller is admitted to
    (`admitted`) and the item sets the page read (`read`)."""
    state: dict[str, Any] = {"rows": [], "admitted": {P, Q}, "read": []}

    async def disclosures(org: str, target: str, **_: Any) -> list[Disclosed]:
        return list(state["rows"])

    async def item_sets(org: str, ids: Iterable[int]) -> dict[int, tuple[ItemRef, ...]]:
        wanted = sorted(i for i in ids if i)
        state["read"].append(wanted)
        return {i: SETS.get(i, ()) for i in wanted}

    async def admitted(org: str, items: Iterable[ItemRef]) -> frozenset[ItemRef]:
        return frozenset(i for i in items if i in state["admitted"])

    async def sources(org: str, items: Iterable[ItemRef]) -> dict[ItemRef, ItemSource]:
        return {i: ItemSource(i.source_uri.rsplit("/", 1)[1], "wiki", True) for i in items}

    monkeypatch.setattr(labelled_list.store, "disclosures", disclosures)
    monkeypatch.setattr(labelled_list.namespace_labels, "item_sets", item_sets)
    monkeypatch.setattr(labelled_list.namespace_labels, "items_admitted", admitted)
    monkeypatch.setattr(labelled_list.item_check, "sources_of", sources)
    return state


def _page(limit: int = 50) -> tuple[list[Any], str | None]:
    input = GovernanceLabelledListInput(
        org="acme", namespace="eng", view="disclosures", limit=limit
    )
    return asyncio.run(labelled_list._disclosures(input))


# Fails when a caller every item's list admits is not shown the items of the set the
# audit row names.
def test_an_admitted_caller_reads_the_items_through_the_set(listed: dict[str, Any]) -> None:
    listed["rows"] = [_row("m1", 41, 2)]
    (row,), cursor = _page()
    assert [i.id for i in row.items] == [disclosure.item_id(P), disclosure.item_id(Q)]
    assert [i.title for i in row.items] == ["p", "q"] and row.sources == []
    assert cursor is None and listed["read"] == [[41]]


# Fails when an item is named to a caller one item's list does not admit, or an item an
# erasure took from the set is not counted.
@pytest.mark.parametrize(
    ("admitted", "row", "counts"),
    [
        ({P}, _row("m1", 41, 2), {"wiki": 2}),
        ({P, Q}, _row("m1", 42, 2), {"": 1, "wiki": 1}),
        ({P, Q}, _row("m1", 43, 1), {"": 1}),
    ],
)
def test_a_set_not_whole_or_not_admitted_is_counted_by_source(
    listed: dict[str, Any], admitted: set[ItemRef], row: Disclosed, counts: dict[str, int]
) -> None:
    listed["rows"], listed["admitted"] = [row], admitted
    (out,), _ = _page()
    assert out.items is None and out.item_count == row.item_count
    assert {s.source: s.count for s in out.sources} == counts


# Fails when a page reads the items of more rows than its bound allows, or skips a row.
def test_a_page_stops_at_its_item_bound(
    listed: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(labelled_list, "DISCLOSED_ITEMS_PAGE", 3)
    listed["rows"] = [_row("m1", 41, 2), _row("m2", 42, 1), _row("m3", 41, 2)]
    out, cursor = _page()
    assert [r.memory_id for r in out] == ["m1", "m2"] and cursor is not None
    listed["rows"] = [_row("m4", 41, 5), _row("m5", 42, 1)]
    out, cursor = _page()
    assert [r.memory_id for r in out] == ["m4"] and cursor is not None
    listed["rows"] = [_row("m6", 42, 1), _row("m7", 42, 1)]
    out, cursor = _page(limit=1)
    assert [r.memory_id for r in out] == ["m6"] and cursor is not None


# Fails when a page whose item sources cannot be read fails, names a source, or carries no
# note: a whole row lists its items untitled, and a counted row counts them under ''.
def test_unread_sources_serve_the_page_untitled_and_noted(
    listed: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    async def unread(org: str, items: Iterable[ItemRef]) -> dict[ItemRef, ItemSource]:
        raise ConnectionError("the sources could not be read")

    monkeypatch.setattr(labelled_list.item_check, "sources_of", unread)
    listed["rows"] = [_row("m1", 41, 2), _row("m2", 42, 2)]
    degradations.begin()
    (whole, counted), _ = _page()
    assert whole.items is not None and [i.title for i in whole.items] == ["", ""]
    assert counted.items is None and {s.source: s.count for s in counted.sources} == {"": 2}
    assert (
        "governance.labelled_list: disclosure_sources_unread (ConnectionError)"
        in degradations.current()
    )

"""Stewardship items count the open marks of a document target's sections: the list,
`attention` (which the reminder shares), `stewardship.get` and a review's answer alike; a
memory item has no count, and a count that cannot be read serves none and notes it
without failing the read."""

from __future__ import annotations

from typing import Any

import pytest

from server.core.datetimes import naive_utc_now
from server.memory.api.models_stewardship import StewardshipAssignInput
from server.memory.app import stewardship as app
from server.observability import degradations
from tests.unit.test_stewardship_assign import ANA, NS, ORG, _World
from tests.unit.test_stewardship_assign import world as world  # the table and the grants
from tests.unit.test_stewardship_documents import URI, _get, _Library, _listed, _review
from tests.unit.test_stewardship_documents import as_ana as as_ana  # a person reviews
from tests.unit.test_stewardship_documents import library as library  # the documents


class _Counts:
    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.counts = {URI: 3}
        self.error: Exception | None = None
        self.asked: list[tuple[str, str, list[str]]] = []
        monkeypatch.setattr(app.marks_read, "open_counts", self.open_counts)

    async def open_counts(self, org: str, namespace: str, uris: Any) -> dict[str, int]:
        self.asked.append((org, namespace, list(uris)))
        if self.error is not None:
            raise self.error
        return {u: n for u, n in self.counts.items() if u in uris}


@pytest.fixture
def counts(monkeypatch: pytest.MonkeyPatch) -> _Counts:
    return _Counts(monkeypatch)


async def _assign(kind: str, key: str) -> None:
    await app.handle_stewardship_assign(
        StewardshipAssignInput(
            org=ORG,
            namespace=NS,
            target_kind=kind,
            target_key=key,
            steward=ANA,
            review_every_days=90,
        )
    )


@pytest.mark.usefixtures("as_ana")
async def test_document_items_carry_open_marks(
    world: _World, library: _Library, counts: _Counts
) -> None:
    """Fails when a document item does not carry its open marks on the list, in
    `attention`, on `stewardship.get` or in a review's answer, or one with none reads as
    unknown."""
    library.write("handbook/clean.md")
    await _assign("document", URI)
    await _assign("document", "handbook/clean.md")
    by_key = {i.target_key: i.open_marks for i in await _listed()}
    assert by_key == {URI: 3, "handbook/clean.md": 0}
    derived = await app.attention(ORG, NS, naive_utc_now())
    assert {i.target_key: i.open_marks for i in derived.items} == by_key
    assert (await _get()).item.open_marks == 3  # type: ignore[union-attr]
    assert sorted(counts.asked[-2][2]) == sorted([URI, "handbook/clean.md"])
    assert (await _review(library.rows[URI]["content_sha256"])).open_marks == 3


async def test_memory_items_carry_none(world: _World, counts: _Counts) -> None:
    """Fails when a memory item carries a count, or its namespace's count is read with no
    document item."""
    world.holds("glossary/sla")
    await _assign("memory", "glossary/sla")
    (item,) = await _listed()
    assert item.open_marks is None and counts.asked == []


async def test_count_failure_serves_none_and_notes(
    world: _World, library: _Library, counts: _Counts
) -> None:
    """Fails when a count that cannot be read fails the list, reads as zero, or is not
    noted."""
    await _assign("document", URI)
    counts.error = RuntimeError("the open-mark table is away")
    with degradations.scoped():
        (item,) = await _listed()
        noted = degradations.current()
    assert item.open_marks is None and item.state is not None
    assert noted == ["stewardship: open_marks_unread (RuntimeError)"]

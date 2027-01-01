"""The writes that store a label as rows already carry it (`labels.record_write` with
`as_stored`): a declassification's rewrite, a restore's or an import's rows
(`snapshot_rows.record_labels`) and the removal entries a reconcile finds on stored rows
(`restore_reconcile.record_carried_removals`). Each stores an entry of an incarnation an
erasure has replaced as it is, where a write that computed its label refuses it
(`tests/unit/test_record_write.py`): the row it rewrites or brings back is read by no one,
and a removal entry the summary lacks would serve a stored row to every reader its removal
leaves out."""

from __future__ import annotations

from collections.abc import Iterator
from datetime import datetime
from typing import Any

import pytest

from server.auth import namespace_labels
from server.memory.app import declassify, labels, restore_reconcile, snapshot_rows
from server.memory.domain.labels import LabelSet
from server.memory.store import declassify as store
from server.memory.store import label_sets

ORG = "acme"
# `hr` was erased after the rows were written: its entries name incarnation 0.
ERASED_AT = 1_700_000_000 * 1_000_000_000


@pytest.fixture
def stored(monkeypatch: pytest.MonkeyPatch) -> Iterator[list[tuple[str, Any]]]:
    """The label state each write stores, by kind: (`set`, entries) and (`removals`, keys)."""
    out: list[tuple[str, Any]] = []

    async def facts(org: str, names: Any) -> dict[str, namespace_labels.NamespaceLabelFacts]:
        held = {"hr": ERASED_AT}
        return {n: namespace_labels.NamespaceLabelFacts(incarnation=held.get(n, 0)) for n in names}

    async def live_removals(org: str, target: str) -> frozenset[Any]:
        return frozenset()

    async def write_set(org: str, shadow: str, label: LabelSet, actor: str) -> bool:
        out.append(("set", label.entries))
        return False

    async def write_removals(org: str, target: str, keys: list[Any], actor: str) -> bool:
        if keys:
            out.append(("removals", list(keys)))
        return False

    async def ready() -> bool:
        return True

    monkeypatch.setattr(namespace_labels, "facts", facts)
    monkeypatch.setattr(namespace_labels, "live_removals", live_removals)
    monkeypatch.setattr(namespace_labels, "label_writes_ready", ready)
    monkeypatch.setattr(namespace_labels, "removals_ready", ready)
    monkeypatch.setattr(labels, "_write_set", write_set)
    monkeypatch.setattr(labels, "_write_removals", write_removals)
    labels._known_sets.clear()
    labels._known_removals.clear()
    yield out
    labels._known_sets.clear()
    labels._known_removals.clear()


async def test_a_restored_row_keeps_the_entry_of_an_erased_incarnation(
    stored: list[tuple[str, Any]],
) -> None:
    """A snapshot taken before `hr` was erased: its row is restored as its label stood."""
    label = LabelSet(("hr#0", "legal#0"), ("wiki#0:everyone",), "person", "person")
    await snapshot_rows.record_labels(ORG, "team", [label], actor="ana")
    assert ("set", ("hr#0", "legal#0")) in stored
    assert ("removals", [("wiki", 0, "everyone")]) in stored


async def test_a_reconcile_stores_the_removal_a_stored_row_carries(
    stored: list[tuple[str, Any]], monkeypatch: pytest.MonkeyPatch
) -> None:
    async def carried() -> list[tuple[str, str, str]]:
        return [(ORG, "team~derived", "hr#0:everyone")]

    monkeypatch.setattr(label_sets, "carried_removals", carried)
    assert await restore_reconcile.record_carried_removals(actor="loom") == 1
    assert stored == [("removals", [("hr", 0, "everyone")])]


async def test_a_declassification_keeps_an_erased_incarnations_entry_on_the_rows_it_rewrites(
    stored: list[tuple[str, Any]], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Dropping `legal` from a row labelled `hr#0` and `legal#0`: the row keeps `hr#0`,
    an entry of an earlier incarnation, and is rewritten."""
    placed: list[tuple[str, ...]] = []

    async def place(org: str, target: str, row: Any, label: LabelSet, done: Any) -> None:
        placed.append(label.entries)
        done()

    monkeypatch.setattr(declassify.declassify_places, "place", place)
    monkeypatch.setattr(declassify, "writer_actor", lambda: "ana@example.com")
    at = datetime(2026, 1, 1)
    row = store.Selected(
        table="loom.memory",
        key=("team~derived", "-", "-", "-", "k1"),
        version=1,
        id="m1",
        title="k1",
        input_namespaces=("hr#0", "legal#0"),
        reach_removed=(),
        label_set_id=1,
        run="",
        writer="ana",
        written_at=at,
        first_written_at=at,
    )
    written: list[Any] = []
    await declassify._rewrite(ORG, "team", [row], ["legal#0"], written)
    assert stored == [("set", ("hr#0",))] and placed == [("hr#0",)] and len(written) == 1

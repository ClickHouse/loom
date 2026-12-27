"""A memory read that serves another principal's per-item row marks its answer `mirrored`,
as a read of a mirror does, so a client's session protection stops that session's automatic
reads and saves (`server.memory.app.per_item_marks`).

A defect these fail on: a read that marks nothing for another writer's row whose label
carries items or a kept entry; one that marks the reader's own kept or labelled row, a
target row, or a shadow row whose label carries neither; one that serves such a row when
the answer cannot be marked.
"""

from __future__ import annotations

from collections.abc import Iterator
from types import SimpleNamespace
from typing import Any

import pytest

from server.core import label_scope, request_work
from server.core.label_scope import LabelScope
from server.core.naming import shadow_of
from server.memory.app import per_item_marks

ORG, NS = "acme", "team"
SHADOW = shadow_of(NS)
ITEMS, PLAIN = 7, 8  # a readable label set that carries items, and one that carries none
SCOPE = LabelScope(
    targets=(NS,), shadows={SHADOW: (ITEMS, PLAIN)}, per_item={SHADOW: frozenset({ITEMS})}
)
ME = "human:ana"


def _row(
    namespace: str = SHADOW, actor: str = "human:bo", label: int = ITEMS, *entries: str
) -> SimpleNamespace:
    return SimpleNamespace(
        namespace=namespace, actor=actor, label_set_id=label, input_namespaces=list(entries)
    )


def test_another_writers_per_item_row_is_foreign() -> None:
    assert label_scope.foreign_per_item(_row(), SCOPE, ME)
    # A row of another writer kept for a person, whatever its set carries.
    assert label_scope.foreign_per_item(_row(SHADOW, "human:bo", PLAIN, "user:bo#kept"), SCOPE, ME)
    # As a mapping too, as the score list selects it.
    assert label_scope.foreign_per_item(vars(_row()), SCOPE, ME)


def test_the_readers_own_rows_and_rows_without_items_are_not() -> None:
    assert not label_scope.foreign_per_item(_row(actor=ME), SCOPE, ME)
    assert not label_scope.foreign_per_item(_row(SHADOW, ME, PLAIN, "user:ana#kept"), SCOPE, ME)
    assert not label_scope.foreign_per_item(_row(NS, label=0), SCOPE, ME)
    assert not label_scope.foreign_per_item(_row(SHADOW, "human:bo", PLAIN, "r#0:x"), SCOPE, ME)


@pytest.fixture
def marks(monkeypatch: pytest.MonkeyPatch) -> Iterator[SimpleNamespace]:
    """A request of `ME` whose scope is `SCOPE`; `state.marked` counts the marks and
    `state.bag` says whether the request can carry one."""
    state = SimpleNamespace(marked=0, bag=True, loaded=0)

    async def scope(org: str, targets: list[str]) -> LabelScope:
        state.loaded += 1
        return SCOPE

    def mark() -> bool:
        held: bool = state.bag
        state.marked += held
        return held

    monkeypatch.setattr(label_scope, "scope", scope)
    monkeypatch.setattr(request_work, "mark_mirrored", mark)
    monkeypatch.setattr(per_item_marks, "writer_actor", lambda: ME)
    yield state


@pytest.mark.asyncio
async def test_a_read_of_another_writers_per_item_row_marks_its_answer(
    marks: SimpleNamespace,
) -> None:
    rows: list[Any] = [_row(NS, label=0), _row()]
    assert await per_item_marks.served(ORG, NS, rows) == rows
    assert marks.marked == 1


@pytest.mark.asyncio
async def test_a_read_of_its_own_rows_marks_nothing(marks: SimpleNamespace) -> None:
    own: list[Any] = [_row(actor=ME), _row(SHADOW, ME, PLAIN, "user:ana#kept")]
    assert await per_item_marks.served(ORG, NS, own) == own
    # Rows of the target alone: the scope is not even read.
    target: list[Any] = [_row(NS, label=0)]
    assert await per_item_marks.served(ORG, NS, target) == target
    assert (marks.marked, marks.loaded) == (0, 1)


@pytest.mark.asyncio
async def test_a_read_that_cannot_mark_its_answer_leaves_those_rows_out(
    marks: SimpleNamespace,
) -> None:
    marks.bag = False
    own, foreign = _row(actor=ME), _row()
    assert await per_item_marks.served(ORG, NS, [own, foreign]) == [own]

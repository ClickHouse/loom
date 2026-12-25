"""When a write drawn from per-item reads may store its items (`labels.per_item_ready`):
only once every live process records item reads and its person erasure tells per-item
rows apart, two marks of separate migrations; an unread fleet answers no."""

from __future__ import annotations

import pytest

from server.auth import machines
from server.core import label_scope
from server.erasure.domain.per_item_rows import PERSON_PER_ITEM_MIGRATION
from server.memory.app import labels


@pytest.mark.parametrize(
    ("reached", "ready"),
    [
        (set(), False),
        ({label_scope.PER_ITEM_MIGRATION}, False),
        ({PERSON_PER_ITEM_MIGRATION}, False),
        ({label_scope.PER_ITEM_MIGRATION, PERSON_PER_ITEM_MIGRATION}, True),
    ],
)
async def test_both_marks_are_needed(
    monkeypatch: pytest.MonkeyPatch, reached: set[int], ready: bool
) -> None:
    asked: list[int] = []

    async def fleet_at_cached(migration: int) -> bool:
        asked.append(migration)
        return migration in reached

    monkeypatch.setattr(machines, "fleet_at_cached", fleet_at_cached)
    assert await labels.per_item_ready() is ready
    assert asked[0] == label_scope.PER_ITEM_MIGRATION


async def test_an_unread_fleet_is_not_ready(monkeypatch: pytest.MonkeyPatch) -> None:
    async def fleet_state(ch: object, migration: int) -> bool | None:
        return None

    machines._fleet.clear()
    monkeypatch.setattr(machines, "fleet_state", fleet_state)
    monkeypatch.setattr(machines, "get_client", lambda: None)
    assert await labels.per_item_ready() is False

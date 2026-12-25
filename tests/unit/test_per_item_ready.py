"""When a write drawn from per-item reads may store its items (`labels.per_item_ready`):
only once every live process records item reads, its person erasure tells per-item rows
apart, and its writes over such a row keep the row's items, three marks of separate
migrations; an unread fleet answers no."""

from __future__ import annotations

from itertools import combinations
from pathlib import Path

import pytest

from server.auth import machines
from server.core import label_scope
from server.erasure.domain.per_item_rows import PERSON_PER_ITEM_MIGRATION
from server.memory.app import labels

MARKS = (
    label_scope.PER_ITEM_MIGRATION,
    PERSON_PER_ITEM_MIGRATION,
    label_scope.PER_ITEM_WRITE_MIGRATION,
)


@pytest.mark.parametrize(
    "reached", [set(c) for n in range(len(MARKS) + 1) for c in combinations(MARKS, n)]
)
async def test_every_mark_is_needed(monkeypatch: pytest.MonkeyPatch, reached: set[int]) -> None:
    async def fleet_at_cached(migration: int) -> bool:
        return migration in reached

    monkeypatch.setattr(machines, "fleet_at_cached", fleet_at_cached)
    assert await labels.per_item_ready() is (reached == set(MARKS))


async def test_an_unread_fleet_is_not_ready(monkeypatch: pytest.MonkeyPatch) -> None:
    async def fleet_state(ch: object, migration: int) -> bool | None:
        return None

    machines._fleet.clear()
    monkeypatch.setattr(machines, "fleet_state", fleet_state)
    monkeypatch.setattr(machines, "get_client", lambda: None)
    assert await labels.per_item_ready() is False


def test_the_write_gate_names_its_file() -> None:
    """A renumber that misses the constant would gate the writes on another file."""
    migrations = Path(__file__).resolve().parents[2] / "schemas" / "migrations"
    name = f"{label_scope.PER_ITEM_WRITE_MIGRATION}_per_item_write_gate.sql"
    assert (migrations / name).is_file()

"""The fleet marks a decision writer reads (`server.memory.app.decision_gates`): the lineage
mark is the decision lineage migration, the people mark needs it and the person erasure's
decision migration, and the revision and removals marks are each their own migration,
whose file the constant names. Every other unit test reads them unset (`conftest`)."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable

import pytest

from server.core import instances
from server.core.paths import MIGRATIONS_DIR
from server.erasure.domain.scopes import PERSON_DECISION_MIGRATION
from server.memory.app import decision_gates
from server.memory.domain.decision_schema import (
    DECISION_LINEAGE_MIGRATION,
    DECISION_REMOVALS_MIGRATION,
    DECISION_REVISION_MIGRATION,
)

Gate = Callable[[], Awaitable[bool]]
Marks = tuple[Gate, Gate, Gate, Gate]
# Each mark that reads its own migration alone: its place in `_decision_marks_unset`'s
# tuple, its migration and that migration's file.
OWN_MARKS = {
    "revision_ready": (2, DECISION_REVISION_MIGRATION, "decision_revision_gate"),
    "removals_ready": (3, DECISION_REMOVALS_MIGRATION, "decision_removals_gate"),
}


@pytest.mark.parametrize(
    ("ran", "lineage", "people"),
    [
        (set(), False, False),
        ({DECISION_LINEAGE_MIGRATION}, True, False),
        ({PERSON_DECISION_MIGRATION}, False, False),
        ({DECISION_LINEAGE_MIGRATION, PERSON_DECISION_MIGRATION}, True, True),
    ],
    ids=["neither", "lineage", "person-erasure", "both"],
)
def test_each_mark_reads_its_migrations(
    _decision_marks_unset: Marks,
    monkeypatch: pytest.MonkeyPatch,
    ran: set[int],
    lineage: bool,
    people: bool,
) -> None:
    """Fails when the lineage mark reads another migration than the lineage one, or the
    people mark holds without both: a decision write would then store a key an older
    build drops or leaves out of a person's erasure."""
    lineage_ready, people_ready, *_ = _decision_marks_unset
    asked: list[int] = []

    async def fleet_at_cached(migration: int) -> bool:
        asked.append(migration)
        return migration in ran

    monkeypatch.setattr(instances, "fleet_at_cached", fleet_at_cached)
    monkeypatch.setattr(decision_gates, "lineage_ready", lineage_ready)
    monkeypatch.setattr(decision_gates, "people_ready", people_ready)
    assert asyncio.run(decision_gates.lineage_ready()) is lineage
    assert asked == [DECISION_LINEAGE_MIGRATION]
    asked.clear()
    assert asyncio.run(decision_gates.people_ready()) is people
    read = [DECISION_LINEAGE_MIGRATION, PERSON_DECISION_MIGRATION]
    assert asked == (read if lineage else read[:1])


@pytest.mark.parametrize("mark", sorted(OWN_MARKS))
@pytest.mark.parametrize("ran", ["lineage-and-person-erasure", "own"])
def test_a_mark_of_its_own_reads_its_own_migration(
    _decision_marks_unset: Marks, monkeypatch: pytest.MonkeyPatch, mark: str, ran: str
) -> None:
    """Fails when the revision or removals mark holds on a fleet that runs the lineage
    migration but not its own: a build there writes records that leave the key's revision
    where it was, so a stamp beside it repeats or skips a revision, or that drop the
    removals their row carries, so a reader the removals leave out reads the record."""
    place, migration, _ = OWN_MARKS[mark]
    running = (
        {migration} if ran == "own" else {DECISION_LINEAGE_MIGRATION, PERSON_DECISION_MIGRATION}
    )
    asked: list[int] = []

    async def fleet_at_cached(m: int) -> bool:
        asked.append(m)
        return m in running

    monkeypatch.setattr(instances, "fleet_at_cached", fleet_at_cached)
    monkeypatch.setattr(decision_gates, mark, _decision_marks_unset[place])
    ready = asyncio.run(getattr(decision_gates, mark)())
    assert (ready, asked) == (ran == "own", [migration])


@pytest.mark.parametrize("mark", sorted(OWN_MARKS))
def test_a_mark_of_its_own_names_its_file(mark: str) -> None:
    """Fails when a constant names another file than its gate's, so a renumber that misses
    it would open the gate on another build, or when the gate holds a statement: it only
    raises the build's schema version."""
    _, migration, name = OWN_MARKS[mark]
    path = MIGRATIONS_DIR / f"{migration}_{name}.sql"
    assert all(line.startswith("--") for line in path.read_text().splitlines())

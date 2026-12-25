"""The fleet marks a decision writer reads (`server.memory.app.decision_gates`): the lineage
mark is the decision lineage migration, and the people mark needs it and the person
erasure's decision migration. Every other unit test reads both unset (`conftest`)."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable

import pytest

from server.auth import machines
from server.erasure.domain.scopes import PERSON_DECISION_MIGRATION
from server.memory.app import decision_gates
from server.memory.domain.decision_schema import DECISION_LINEAGE_MIGRATION

Gate = Callable[[], Awaitable[bool]]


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
    _decision_marks_unset: tuple[Gate, Gate],
    monkeypatch: pytest.MonkeyPatch,
    ran: set[int],
    lineage: bool,
    people: bool,
) -> None:
    """Fails when the lineage mark reads another migration than the lineage one, or the
    people mark holds without both: a decision write would then store a key an older
    build drops or leaves out of a person's erasure."""
    lineage_ready, people_ready = _decision_marks_unset
    asked: list[int] = []

    async def fleet_at_cached(migration: int) -> bool:
        asked.append(migration)
        return migration in ran

    monkeypatch.setattr(machines, "fleet_at_cached", fleet_at_cached)
    monkeypatch.setattr(decision_gates, "lineage_ready", lineage_ready)
    monkeypatch.setattr(decision_gates, "people_ready", people_ready)
    assert asyncio.run(decision_gates.lineage_ready()) is lineage
    assert asked == [DECISION_LINEAGE_MIGRATION]
    asked.clear()
    assert asyncio.run(decision_gates.people_ready()) is people
    read = [DECISION_LINEAGE_MIGRATION, PERSON_DECISION_MIGRATION]
    assert asked == (read if lineage else read[:1])

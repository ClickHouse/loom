"""The fleet marks a decision writer reads (`server.memory.app.decision_gates`): the lineage
mark is the decision lineage migration, the people mark needs it and the person erasure's
decision migration, the revision, removals and narrowing keys marks are each their own
migration, whose file the constant names, the maker backfill mark is the decision
categories migration, the versions mark needs the people marks and the versions
migration, and the links mark needs the versions mark and the lineage links migration,
the files of both named by their constants. Every other unit test reads them unset
(`conftest`)."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable

import pytest

from server.core import instances
from server.core.paths import MIGRATIONS_DIR
from server.erasure.domain.scopes import PERSON_DECISION_MIGRATION
from server.memory.app import decision_gates
from server.memory.domain.decision_categories import DECISION_CATEGORIES_MIGRATION
from server.memory.domain.decision_lineage_links import DECISION_LINKS_MIGRATION
from server.memory.domain.decision_schema import (
    DECISION_LINEAGE_MIGRATION,
    DECISION_REMOVALS_MIGRATION,
    DECISION_REVISION_MIGRATION,
)
from server.memory.domain.decision_scope import DECISION_NARROWING_KEYS_MIGRATION
from server.memory.domain.decision_versions import DECISION_VERSIONS_MIGRATION

Gate = Callable[[], Awaitable[bool]]
# Each mark that reads its own migration alone: its place in `_decision_marks_unset`'s
# tuple, its migration and that migration's file.
OWN_MARKS = {
    "revision_ready": (2, DECISION_REVISION_MIGRATION, "decision_revision_gate"),
    "removals_ready": (6, DECISION_REMOVALS_MIGRATION, "decision_removals_gate"),
    "narrowing_keys_ready": (7, DECISION_NARROWING_KEYS_MIGRATION, "decision_narrowing_keys_gate"),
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
    _decision_marks_unset: tuple[Gate, ...],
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
    _decision_marks_unset: tuple[Gate, ...], monkeypatch: pytest.MonkeyPatch, mark: str, ran: str
) -> None:
    """Fails when the revision, removals or narrowing keys mark holds on a fleet that runs
    the lineage migration but not its own: a build there writes records that leave the
    key's revision where it was, so a stamp beside it repeats or skips a revision, or that
    drop the removals their row carries, so a reader the removals leave out reads the
    record, or reads a narrowing's move under its part's list origin key as a part's
    copy."""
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


@pytest.mark.parametrize(
    "ran",
    [{DECISION_LINEAGE_MIGRATION, PERSON_DECISION_MIGRATION}, {DECISION_CATEGORIES_MIGRATION}],
    ids=["lineage-and-person-erasure", "categories"],
)
def test_the_maker_backfill_mark_reads_the_categories_migration(
    _decision_marks_unset: tuple[Gate, ...], monkeypatch: pytest.MonkeyPatch, ran: set[int]
) -> None:
    """Fails when the maker backfill mark holds on a fleet below the decision categories
    migration: a server there still stores the extractor as a mined decision's maker,
    behind the backfill's cursor."""
    asked: list[int] = []

    async def fleet_at_cached(migration: int) -> bool:
        asked.append(migration)
        return migration in ran

    monkeypatch.setattr(instances, "fleet_at_cached", fleet_at_cached)
    monkeypatch.setattr(decision_gates, "maker_backfill_ready", _decision_marks_unset[3])
    ready = asyncio.run(decision_gates.maker_backfill_ready())
    assert (ready, asked) == (DECISION_CATEGORIES_MIGRATION in ran, [DECISION_CATEGORIES_MIGRATION])


@pytest.mark.parametrize(
    ("people", "ran", "want"),
    [(False, True, False), (True, False, False), (True, True, True)],
    ids=["people-unset", "versions-unset", "both"],
)
def test_the_versions_mark_needs_the_people_marks_and_its_own_migration(
    _decision_marks_unset: tuple[Gate, ...],
    monkeypatch: pytest.MonkeyPatch,
    people: bool,
    ran: bool,
    want: bool,
) -> None:
    """Fails when a placement is open while a live server runs below the versions
    migration or before the people marks hold."""

    async def people_ready() -> bool:
        return people

    async def fleet_at_cached(migration: int) -> bool:
        return ran and migration == DECISION_VERSIONS_MIGRATION

    monkeypatch.setattr(instances, "fleet_at_cached", fleet_at_cached)
    monkeypatch.setattr(decision_gates, "people_ready", people_ready)
    monkeypatch.setattr(decision_gates, "versions_ready", _decision_marks_unset[4])
    assert asyncio.run(decision_gates.versions_ready()) is want


def test_the_versions_mark_names_its_comment_only_file() -> None:
    """Fails when the constant names another file than the versions gate's, so a renumber
    that misses it would open placements on another build."""
    gate = MIGRATIONS_DIR / f"{DECISION_VERSIONS_MIGRATION}_decision_versions_gate.sql"
    lines = [ln for ln in gate.read_text().splitlines() if ln.strip()]
    assert lines and all(ln.startswith("--") for ln in lines)


@pytest.mark.parametrize(
    ("versions", "ran", "want"),
    [(False, True, False), (True, False, False), (True, True, True)],
    ids=["versions-unset", "links-unset", "both"],
)
def test_the_links_mark_needs_the_versions_mark_and_its_own_migration(
    _decision_marks_unset: tuple[Gate, ...],
    monkeypatch: pytest.MonkeyPatch,
    versions: bool,
    ran: bool,
    want: bool,
) -> None:
    """Fails when lineage links are written while a live server runs below the links
    migration, whose purge and privacy cascade leave the link rows naming what they
    removed, or before every server keeps one record per mined decision."""
    asked: list[int] = []

    async def versions_ready() -> bool:
        return versions

    async def fleet_at_cached(migration: int) -> bool:
        asked.append(migration)
        return ran and migration == DECISION_LINKS_MIGRATION

    monkeypatch.setattr(instances, "fleet_at_cached", fleet_at_cached)
    monkeypatch.setattr(decision_gates, "versions_ready", versions_ready)
    monkeypatch.setattr(decision_gates, "links_ready", _decision_marks_unset[5])
    assert asyncio.run(decision_gates.links_ready()) is want
    assert asked == ([DECISION_LINKS_MIGRATION] if versions else [])


def test_the_links_mark_names_its_comment_only_file() -> None:
    """Fails when the constant names another file than the links gate's, so a renumber
    that misses it would open the gate on another build."""
    gate = MIGRATIONS_DIR / f"{DECISION_LINKS_MIGRATION}_decision_lineage_links_gate.sql"
    lines = [ln for ln in gate.read_text().splitlines() if ln.strip()]
    assert lines and all(ln.startswith("--") for ln in lines)

"""The read of the record each decision key is judged by (`records.judged_record_labels`)
on clickhouse-local, against `loom.memory_records` as schema.sql has it: the extractor's
active record when it holds one at the key, else the first by writer, and of one writer's
racing records the newest; a superseded record is never the one. The record `_active` takes
from a reader's own read (`decision_sample._preferred`) is the same one for a reader who
reads every record, and another one or none, which `mined_on_items` then drops, for a
reader who does not read the judged record. The rows pin the extractor-first, writer
(through `user_id`) and version keys of both orders, and `_preferred`'s record id: the
pick changes when an order loses one of them. The statement's `identity_agent`,
`session_id` and record-id terms have no row here; its text pins them
(`test_decision_strata_report.py`)."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from typing import Any, NamedTuple

import pytest

from server.core import label_scope
from server.core.label_scope import LabelScope
from server.memory.app import decision_sample
from server.memory.domain.lineage import EXTRACTOR_WRITER
from server.memory.store import records
from server.memory.store.records import DecisionRecord, JudgedRecord
from tests.unit.clickhouse_local import CLICKHOUSE, LocalCH, ddl

needs_clickhouse = pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")

ORG, NS = "acme", "policies"
ENTRY = "finance#1:default_label"
# A writer whose agent sorts before the extractor's, so that writer order alone does not
# put the extractor's record first.
ANN = ("analyst", "ann", "-")
ALICE, BOB = ("reviewer", "alice", "-"), ("reviewer", "bob", "-")
AT = datetime.min.replace(tzinfo=UTC)
COLUMNS = (
    "org, namespace, schema_name, memory_key, record_id, identity_agent, user_id, session_id, "
    "status, version, reach_removed"
)


class _Record(NamedTuple):
    key: str
    n: int
    writer: tuple[str, str, str]
    version: int
    status: str = "active"
    removed: tuple[str, ...] = ()


RECORDS = [
    # The extractor's record, carrying the removal, beside another writer's that sorts
    # first by writer and has the higher version: the extractor-first key alone picks it.
    _Record("k1", 11, ANN, 9),
    _Record("k1", 12, EXTRACTOR_WRITER, 1, removed=(ENTRY,)),
    # No extractor's record: the first writer by name, whose record carries the removal,
    # has the lower version and the larger id: the writer key alone picks it.
    _Record("k2", 21, BOB, 2),
    _Record("k2", 22, ALICE, 1, removed=(ENTRY,)),
    # Two racing records of the extractor, the newer on the larger id: the version key
    # alone picks it.
    _Record("k3", 31, EXTRACTOR_WRITER, 1),
    _Record("k3", 32, EXTRACTOR_WRITER, 5),
    # The extractor's record was superseded: another writer's active one.
    _Record("k4", 41, EXTRACTOR_WRITER, 9, status="superseded"),
    _Record("k4", 42, BOB, 1),
    # The key's only active record carries the removal.
    _Record("k5", 51, EXTRACTOR_WRITER, 1, removed=(ENTRY,)),
    # Two racing records of the extractor at one version: the smaller id, which pins
    # `_preferred`'s last key when the read returns the larger first.
    _Record("k6", 61, EXTRACTOR_WRITER, 3),
    _Record("k6", 62, EXTRACTOR_WRITER, 3),
]
KEYS = sorted({r.key for r in RECORDS})


def _rid(n: int) -> str:
    return f"00000000-0000-0000-0000-{n:012d}"


# The record each key is judged by, and whether it carries a label.
JUDGED = {
    "k1": JudgedRecord(_rid(12), True),
    "k2": JudgedRecord(_rid(22), True),
    "k3": JudgedRecord(_rid(32), False),
    "k4": JudgedRecord(_rid(42), False),
    "k5": JudgedRecord(_rid(51), True),
    "k6": JudgedRecord(_rid(61), False),
}


def _row(r: _Record) -> str:
    agent, user_id, session_id = r.writer
    return (
        f"('{ORG}', '{NS}', 'decision', '{r.key}', '{_rid(r.n)}', '{agent}', '{user_id}', "
        f"'{session_id}', '{r.status}', {r.version}, {list(r.removed)!r})"
    )


SETUP = (
    ddl("memory_records"),
    ddl("memory"),
    f"INSERT INTO loom.memory_records ({COLUMNS}) VALUES {', '.join(map(_row, RECORDS))}",
)


def _judged() -> dict[str, JudgedRecord]:
    return asyncio.run(records.judged_record_labels(ORG, NS, KEYS, ch=LocalCH(*SETUP)))  # type: ignore[arg-type]


def _taken(monkeypatch: pytest.MonkeyPatch, unheld: tuple[str, ...]) -> dict[str, str]:
    """The record id `_active` takes at each key, for a reader whose label condition does
    not hold `unheld`."""

    async def scope_of(org: str, targets: Any) -> LabelScope:
        return LabelScope(targets=tuple(sorted(targets)), unheld={NS: unheld} if unheld else {})

    monkeypatch.setattr(label_scope, "scope", scope_of)
    monkeypatch.setattr(records, "_default_client", lambda: LocalCH(*SETUP))
    taken = asyncio.run(decision_sample._active(ORG, [(NS, k) for k in KEYS]))
    return {key: r.record_id for (_, key), r in taken.items()}


@needs_clickhouse
async def test_edit_and_review_read_one_current_record_per_writer(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Concurrent inserts can leave two active ids. Neither read should depend on row order."""

    async def scope_of(org: str, targets: Any) -> LabelScope:
        return LabelScope(targets=tuple(sorted(targets)), unheld={})

    monkeypatch.setattr(label_scope, "scope", scope_of)
    # The newer version has the larger id at k3, the smaller at k7.
    rows = [
        _Record("k7", 71, ALICE, 5),
        _Record("k7", 72, ALICE, 1),
        _Record("k7", 73, BOB, 7),
        _Record("k7", 74, ("reviewer", "alice", "session"), 3),
        _Record("k7", 75, ("other", "alice", "-"), 9),
    ]
    ch = LocalCH(
        *SETUP,
        f"INSERT INTO loom.memory_records ({COLUMNS}) VALUES {', '.join(map(_row, rows))}",
    )
    got = await records.active_decision_records(
        ORG,
        NS,
        ["k3", "k6", "k7"],
        ch=ch,  # type: ignore[arg-type]
    )
    assert sorted((r.record_id, r.version) for r in got) == [
        (_rid(32), 5),
        (_rid(61), 3),
        (_rid(71), 5),
        (_rid(73), 7),
        (_rid(74), 3),
        (_rid(75), 9),
    ]


def test_preferred_takes_the_extractors_record_else_the_first_writers_newest() -> None:
    """`_preferred` alone, over each key's active records in either order: it takes the
    record each key is judged by, so a key dropped from it fails here."""
    for key in KEYS:
        active = [
            DecisionRecord(r.key, "{}", AT, False, _rid(r.n), r.writer, version=r.version)
            for r in RECORDS
            if r.key == key and r.status == "active"
        ]
        for read in (active, active[::-1]):
            assert min(read, key=decision_sample._preferred).record_id == JUDGED[key].record_id


@needs_clickhouse
def test_each_key_is_judged_by_the_extractors_record_else_the_first_writers_newest() -> None:
    assert _judged() == JUDGED


@needs_clickhouse
def test_a_reader_who_reads_every_record_takes_the_record_each_key_is_judged_by(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when `_preferred` and the statement's order part ways: a reader who reads
    every record would take another record than the one its key is judged by, and
    `mined_on_items` would drop a decision it should count."""
    judged = {key: j.record_id for key, j in _judged().items()}
    assert _taken(monkeypatch, ()) == judged


@needs_clickhouse
def test_a_reader_who_does_not_read_the_judged_record_takes_another_or_none(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Without the removal, the reader reads Ann's record at k1 and Bob's at k2, neither
    the one its key is judged by, and no record at k5: `mined_on_items` keeps none of the
    three decisions for it."""
    judged = {key: j.record_id for key, j in _judged().items()}
    taken = _taken(monkeypatch, (ENTRY,))
    assert taken == {
        "k1": _rid(11),
        "k2": _rid(21),
        "k3": _rid(32),
        "k4": _rid(42),
        "k6": _rid(61),
    }
    assert {key for key in KEYS if taken.get(key) != judged[key]} == {"k1", "k2", "k5"}

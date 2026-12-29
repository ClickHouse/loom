"""The read of the record each decision key is judged by (`records.judged_record_labels`)
on clickhouse-local, against `loom.memory_records` as schema.sql has it: the extractor's
active record when it holds one at the key, else the first by writer, and of one writer's
racing records the newest; a superseded record is never the one. The record `_active` takes
from a reader's own read (`decision_sample._preferred`) is the same one for a reader who
reads every record, and another one, which `mined_on_items` then drops, for a reader who
does not read the judged record."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

from server.core import label_scope
from server.core.label_scope import LabelScope
from server.memory.app import decision_sample
from server.memory.store import records
from server.memory.store.records import JudgedRecord
from tests.unit.clickhouse_local import CLICKHOUSE, LocalCH, ddl

pytestmark = pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")

ORG, NS = "acme", "policies"
ENTRY = "finance#1:default_label"
EXTRACTOR = ("loom-decisions", "-", "-")
ALICE, BOB = ("reviewer", "alice", "-"), ("reviewer", "bob", "-")
COLUMNS = (
    "org, namespace, schema_name, memory_key, record_id, identity_agent, user_id, session_id, "
    "status, version, reach_removed"
)


def _rid(n: int) -> str:
    return f"00000000-0000-0000-0000-{n:012d}"


def _row(
    key: str,
    n: int,
    writer: tuple[str, str, str],
    version: int,
    *,
    status: str = "active",
    removed: tuple[str, ...] = (),
) -> str:
    agent, user_id, session_id = writer
    return (
        f"('{ORG}', '{NS}', 'decision', '{key}', '{_rid(n)}', '{agent}', '{user_id}', "
        f"'{session_id}', '{status}', {version}, {list(removed)!r})"
    )


ROWS = [
    # The extractor's record, carrying a removal, beside a newer one by another writer.
    _row("k1", 11, ALICE, 9),
    _row("k1", 12, EXTRACTOR, 1, removed=(ENTRY,)),
    # No extractor's record: the first writer by name, whose record carries the removal.
    _row("k2", 21, BOB, 1),
    _row("k2", 22, ALICE, 2, removed=(ENTRY,)),
    # Two racing records of the extractor: the newest.
    _row("k3", 31, EXTRACTOR, 5),
    _row("k3", 32, EXTRACTOR, 1),
    # The extractor's record was superseded: another writer's active one.
    _row("k4", 41, EXTRACTOR, 9, status="superseded"),
    _row("k4", 42, BOB, 1),
]
KEYS = ["k1", "k2", "k3", "k4"]
SETUP = (
    ddl("memory_records"),
    ddl("memory"),
    f"INSERT INTO loom.memory_records ({COLUMNS}) VALUES {', '.join(ROWS)}",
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


def test_each_key_is_judged_by_the_extractors_record_else_the_first_writers_newest() -> None:
    assert _judged() == {
        "k1": JudgedRecord(_rid(12), True),
        "k2": JudgedRecord(_rid(22), True),
        "k3": JudgedRecord(_rid(31), False),
        "k4": JudgedRecord(_rid(42), False),
    }


def test_a_reader_who_reads_every_record_takes_the_record_each_key_is_judged_by(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when `_preferred` and the statement's order part ways: a reader who reads
    every record would take another record than the one its key is judged by, and
    `mined_on_items` would drop a decision it should count."""
    judged = {key: j.record_id for key, j in _judged().items()}
    assert _taken(monkeypatch, ()) == judged


def test_a_reader_who_does_not_read_the_judged_record_takes_another_or_none(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Without the removal, the reader reads Alice's record at k1, which is not the one k1
    is judged by, and no record at k2 but Bob's, which is not either: `mined_on_items`
    keeps neither decision for it."""
    judged = {key: j.record_id for key, j in _judged().items()}
    taken = _taken(monkeypatch, (ENTRY,))
    assert taken == {"k1": _rid(11), "k2": _rid(21), "k3": _rid(31), "k4": _rid(42)}
    assert {key for key in KEYS if taken[key] != judged[key]} == {"k1", "k2"}

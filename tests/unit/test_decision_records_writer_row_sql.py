"""The active decision records a request reads (`records.active_decision_records`), and the
versions it reads by id (`records.decision_record_versions`), judged by their writer's memory
row at the key: on clickhouse-local against `loom.memory_records` and `loom.memory` as
schema.sql has them, and under Postgres with the history read on clickhouse-local.

The record each key is judged by (`records.judged_record_labels`), which a report's stored
figures leave out when it carries a label, carries its writer's row's label the same way.

A decision record carries the removals its writer's row had when the record was written. The
row can take one after that without the record being written again: a `memory.set` under the
writer's identity stores the union of its own label and the revised version's, and writes no
record. The decision reads (decision trust, the worklist's people fields, the conflict list's
decision people, an answer's decision versions) then must not serve the active record to a
reader that the row's removal leaves out, as the Postgres reads judge a head by that row
(`pg_records._hidden`): the row's newest version, of any type and deleted or not. A record
whose writer has no row at the key (`memory.record.write` alone) is judged by its own label,
and so is a superseded version, as a closed version is."""

from __future__ import annotations

from datetime import datetime
from typing import Any, NamedTuple

import pytest

from server.core import label_scope, pg
from server.core.label_scope import LabelScope
from server.memory.store import pg_records, records
from server.memory.store.records import JudgedRecord
from tests.unit.clickhouse_local import CLICKHOUSE, LocalCH, ddl

needs_clickhouse = pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")

ORG, NS = "acme", "policies"
ENTRY = "finance#1:everyone"
ALICE, BOB, CAROL = ("bot", "alice", "-"), ("bot", "bob", "-"), ("bot", "carol", "-")
DAN, ERIN = ("bot", "dan", "-"), ("bot", "erin", "-")
RECORD_COLUMNS = (
    "org, namespace, schema_name, memory_key, record_id, identity_agent, user_id, session_id, "
    "status, version, reach_removed"
)
ROW_COLUMNS = (
    "org, namespace, agent, user_id, session_id, memory_key, memory_type, value, version, "
    "tombstoned_at, reach_removed"
)


class _Row(NamedTuple):
    key: str
    writer: tuple[str, str, str]
    version: int
    removed: tuple[str, ...] = ()
    memory_type: str = "decision"
    deleted: bool = False


def _rid(n: int) -> str:
    return f"00000000-0000-0000-0000-{n:012d}"


# Each key's one active record, written with no removal.
RECORDS = {"k1": (1, ALICE), "k2": (2, BOB), "k3": (3, CAROL), "k4": (4, DAN), "k5": (5, ERIN)}
# Alice's version at k1 that her active record superseded, written with no removal.
SUPERSEDED = 6
ROWS = [
    # The writer's row took the removal after its record was written.
    _Row("k1", ALICE, 1),
    _Row("k1", ALICE, 2, (ENTRY,)),
    # No removal on either.
    _Row("k2", BOB, 1),
    # The row lost the removal it had (a declassification): its newest version is judged.
    _Row("k3", CAROL, 1, (ENTRY,)),
    _Row("k3", CAROL, 2),
    # No row at the key: the record is judged by its own label.
    # A rewrite under another type that took the removal, then a delete of it.
    _Row("k5", ERIN, 1),
    _Row("k5", ERIN, 2, (ENTRY,), memory_type="fact", deleted=True),
]
KEYS = sorted(RECORDS)


def _record(key: str, n: int, writer: tuple[str, str, str], status: str = "active") -> str:
    agent, user_id, session_id = writer
    return (
        f"('{ORG}', '{NS}', 'decision', '{key}', '{_rid(n)}', '{agent}', '{user_id}', "
        f"'{session_id}', '{status}', {n}, [])"
    )


VERSIONS = [
    *(_record(key, n, writer) for key, (n, writer) in RECORDS.items()),
    _record("k1", SUPERSEDED, ALICE, "superseded"),
]


def _row(r: _Row) -> str:
    agent, user_id, session_id = r.writer
    deleted = "toDateTime('2000-01-01 00:00:00')" if r.deleted else "NULL"
    return (
        f"('{ORG}', '{NS}', '{agent}', '{user_id}', '{session_id}', '{r.key}', "
        f"'{r.memory_type}', 'v', {r.version}, {deleted}, {list(r.removed)!r})"
    )


SETUP = (
    ddl("memory_records"),
    ddl("memory"),
    f"INSERT INTO loom.memory_records ({RECORD_COLUMNS}) VALUES {', '.join(VERSIONS)}",
    f"INSERT INTO loom.memory ({ROW_COLUMNS}) VALUES {', '.join(map(_row, ROWS))}",
)


def _reader(monkeypatch: pytest.MonkeyPatch, unheld: tuple[str, ...]) -> None:
    """The request reads as a reader whose label condition does not hold `unheld`."""

    async def scope_of(org: str, targets: Any) -> LabelScope:
        return LabelScope(targets=tuple(sorted(targets)), unheld={NS: unheld} if unheld else {})

    monkeypatch.setattr(label_scope, "scope", scope_of)


async def _served(monkeypatch: pytest.MonkeyPatch, unheld: tuple[str, ...]) -> list[str]:
    """The keys whose active record that reader is served."""
    _reader(monkeypatch, unheld)
    got = await records.active_decision_records(ORG, NS, KEYS, ch=LocalCH(*SETUP))  # type: ignore[arg-type]
    return sorted(r.memory_key for r in got)


async def _versions(monkeypatch: pytest.MonkeyPatch, unheld: tuple[str, ...]) -> list[str]:
    """The versions that reader is served of those it names by key and id."""
    _reader(monkeypatch, unheld)
    refs = [*((key, _rid(n)) for key, (n, _) in RECORDS.items()), ("k1", _rid(SUPERSEDED))]
    got = await records.decision_record_versions(ORG, NS, refs, ch=LocalCH(*SETUP))  # type: ignore[arg-type]
    return sorted(r.record_id for r in got)


@needs_clickhouse
async def test_a_record_is_hidden_with_the_writer_row_that_took_a_removal_since(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails while the read judges each record by its own label: the reader would be
    served Alice's record at k1 and Erin's at k5, whose rows it is not served."""
    assert await _served(monkeypatch, (ENTRY,)) == ["k2", "k3", "k4"]


@needs_clickhouse
async def test_an_active_version_read_by_id_is_hidden_with_its_writer_row(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Alice's and Erin's active versions are left out; the version Alice's active record
    superseded is judged by its own label, as a closed version is."""
    assert await _versions(monkeypatch, (ENTRY,)) == [_rid(n) for n in (2, 3, 4, SUPERSEDED)]


@needs_clickhouse
async def test_the_record_a_key_is_judged_by_carries_its_writer_rows_label() -> None:
    """`judged_record_labels`, read whatever the request reads, says a record carries a
    label by its writer's row, so a report's stored figures leave out Alice's and Erin's
    decisions as they leave out their rows; Dan's record, with no row, by its own label."""
    judged = await records.judged_record_labels(ORG, NS, KEYS, ch=LocalCH(*SETUP))  # type: ignore[arg-type]
    assert judged == {
        key: JudgedRecord(_rid(n), key in ("k1", "k5")) for key, (n, _) in RECORDS.items()
    }


@needs_clickhouse
async def test_a_reader_who_holds_the_removal_reads_every_record(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert await _served(monkeypatch, ()) == KEYS
    assert await _versions(monkeypatch, ()) == [_rid(n) for n in range(1, SUPERSEDED + 1)]


@needs_clickhouse
async def test_under_postgres_a_hidden_head_is_not_read_from_the_history(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Under Postgres the head read leaves out Alice's head, whose row the request is not
    served (`pg_records._served`), and the history holds its version active too: the read
    of the versions no head holds leaves it out, on the first read and on a retry, which
    reads no head. Bob's version is his head; the superseded one is read from the
    history."""
    alice, bob, older = _rid(1), _rid(2), _rid(SUPERSEDED)
    history = LocalCH(
        ddl("memory_record_versions"),
        "INSERT INTO loom.memory_record_versions "
        "(org, namespace, schema_name, memory_key, record_id, identity_agent, user_id, "
        "session_id, status, version) VALUES "
        f"('{ORG}', '{NS}', 'decision', 'k1', '{alice}', 'bot', 'alice', '-', 'active', 1), "
        f"('{ORG}', '{NS}', 'decision', 'k1', '{older}', 'bot', 'alice', '-', 'active', 1), "
        f"('{ORG}', '{NS}', 'decision', 'k1', '{older}', 'bot', 'alice', '-', 'superseded', 2)",
    )
    asked: list[list[str]] = []

    async def heads_of_pairs(org: str, ns: str, schema: str, pairs: Any) -> list[Any]:
        head = {"rid": bob, "memory_key": "k2", "record_json": "{}", "valid_at": None}
        return [head | {"created_at": datetime(2026, 1, 1)} | _writer(BOB)]

    async def hidden_heads(org: str, ns: str, record_ids: Any) -> set[str]:
        asked.append(sorted(record_ids))
        return {alice} & set(record_ids)

    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(pg_records, "heads_of_pairs", heads_of_pairs)
    monkeypatch.setattr(pg_records, "hidden_heads", hidden_heads)
    refs = [("k1", alice), ("k2", bob), ("k1", older)]
    found = await records.decision_record_versions(ORG, NS, refs, ch=history)  # type: ignore[arg-type]
    assert sorted(r.record_id for r in found) == sorted([bob, older])
    again = await records.decision_record_versions(ORG, NS, refs, ch=history, heads=False)  # type: ignore[arg-type]
    assert [r.record_id for r in again] == [older]
    assert asked == [sorted([alice, older]), sorted([alice, bob, older])]


def _writer(writer: tuple[str, str, str]) -> dict[str, str]:
    return dict(zip(("identity_agent", "user_id", "session_id"), writer, strict=True))

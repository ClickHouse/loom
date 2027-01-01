"""The decision purge's delete of the conflict rows that name a record it deletes: bound
to the record ids the purge read, on either side of the conflict, at the keys it takes,
sent after the records and before the record history those ids are read from, in the
derived purge for a record of any schema. The cases that seed rows run `delete_rows` as
real SQL on clickhouse-local."""

from __future__ import annotations

import uuid
from collections.abc import Collection, Mapping
from pathlib import Path
from typing import Any

import pytest

from server.memory.store import decision_purge as store
from tests.unit import clickhouse_local
from tests.unit.ch_fake import RecordingCH

needs_clickhouse = pytest.mark.skipif(
    clickhouse_local.CLICKHOUSE is None, reason="needs the clickhouse binary"
)

ORG, NS = "o", "team"
KEY = "decision:aaaaaaaaaaaaaaaa~0123456789abcdef"
OTHER_KEY = "decision:bbbbbbbbbbbbbbbb~0123456789abcdef"
PERSON: store.Identity = ("planner", "u1", "-")
CONFLICTS = "loom.memory_record_conflicts"
RECORD_TABLES = ("loom.memory_records", "loom.memory_record_versions")
# Every table `delete_rows` sends a statement to, with the view that fills the record
# history the purge reads its record ids from.
_SETUP = (
    *(
        clickhouse_local.ddl(table)
        for table in (
            "memory_records",
            "memory_record_versions",
            "memory_record_fields",
            "memory_record_conflicts",
            "memory_doc_stats",
            "memory_reinforcement",
            "memory_folds",
            "entity_type_rows",
        )
    ),
    clickhouse_local.ddl_less_vector_codec("memory_chunks"),
    clickhouse_local.view("memory_record_versions_mv"),
)
# The statements `delete_rows` sends for a key that holds a record id and a memory id.
_STATEMENTS = 10


async def test_a_purge_with_record_ids_and_no_memory_id_sends_the_conflict_delete() -> None:
    """A kind's record names no memory id, so a purge can hold record ids and no memory
    id: it sends one statement on the conflict table, with those ids and the group's keys.
    Fails when the statement waits for a memory id, and when the purge sends one with no
    record id read."""
    ch = RecordingCH()
    sent = await store.delete_rows(ORG, NS, [KEY], {}, ["r2", "r1"], ch=ch)
    assert sent == len(ch.statements(kind="execute"))
    (conflicts,) = ch.statements(CONFLICTS, kind="execute")
    assert (conflicts.params["record_ids"], conflicts.params["keys"]) == (["r1", "r2"], [KEY])
    ch = RecordingCH()
    await store.delete_rows(ORG, NS, [KEY], {}, [], ch=ch)
    assert not ch.statements(CONFLICTS, kind="execute")


def _record(
    key: str, record_id: str, writer: store.Identity = store.EXTRACTOR, schema: str = "decision"
) -> dict[str, Any]:
    agent, user_id, session_id = writer
    return {
        "org": ORG,
        "namespace": NS,
        "schema_name": schema,
        "memory_key": key,
        "record_id": record_id,
        "identity_agent": agent,
        "user_id": user_id,
        "session_id": session_id,
        "record_json": '{"outcome": "We retry three times."}',
        "version": 1,
    }


def _conflict(
    version: int, key: str, prior: str, incoming: str, schema: str = "decision"
) -> dict[str, Any]:
    """A conflict row as the write of a kind's record stores one: both records' values
    of the field and their ids, and no memory id."""
    return {
        "org": ORG,
        "namespace": NS,
        "schema_name": schema,
        "memory_key": key,
        "field_name": "outcome",
        "prior_value": '"We retry three times."',
        "incoming_value": '"We retry twice."',
        "prior_record_id": prior,
        "incoming_record_id": incoming,
        "version": version,
    }


async def _seed_conflicts(
    ch: clickhouse_local.KeptCH, sides: Mapping[str, tuple[str, str, str]]
) -> None:
    """One conflict row for each of `sides` (its key, its prior record and its incoming
    record), at the version of its position."""
    await ch.insert(CONFLICTS, [_conflict(i, *side) for i, side in enumerate(sides.values())])


async def _conflicts_left(ch: clickhouse_local.KeptCH, sides: Mapping[str, Any]) -> list[str]:
    """The names in `sides` of the conflict rows the table holds."""
    left = await ch.query_all(f"SELECT version FROM {CONFLICTS} ORDER BY version")
    return [list(sides)[int(r["version"])] for r in left]


async def _records_left(ch: clickhouse_local.KeptCH) -> dict[str, set[str]]:
    """The record ids each record table holds."""
    left = {}
    for table in RECORD_TABLES:
        rows = await ch.query_all(f"SELECT DISTINCT toString(record_id) AS id FROM {table}")
        left[table] = {str(r["id"]) for r in rows}
    return left


@needs_clickhouse
async def test_a_purge_deletes_the_conflict_rows_naming_its_records_and_no_other(
    tmp_path: Path,
) -> None:
    """Conflict rows of a kind's records, which name no memory id, at a key where the
    extractor and another writer each hold two records. The purge of the extractor's key
    deletes the row between its two records and each row pairing one of them with the
    other writer's record, as the prior or the incoming one, since each holds a purged
    record's value of the field. The row between the other writer's two records and the
    extractor's row at a key outside the purge stay, as do those records, and so does a
    row at that other key naming a purged record, which no record write stores: the
    statement reaches the purge's keys alone. Fails when a conflict row naming a purged
    record is left once its records are gone, when the purge takes a conflict row that
    names none, or when it takes one at a key it was not given."""
    mine, theirs, apart = ([str(uuid.uuid4()) for _ in range(2)] for _ in range(3))
    ch = clickhouse_local.KeptCH(tmp_path, *_SETUP)
    await ch.insert(
        "loom.memory_records",
        [
            *(_record(KEY, record_id) for record_id in mine),
            *(_record(KEY, record_id, PERSON) for record_id in theirs),
            *(_record(OTHER_KEY, record_id) for record_id in apart),
        ],
    )
    sides = {
        "both records purged": (KEY, mine[0], mine[1]),
        "the prior record purged": (KEY, mine[1], theirs[0]),
        "the incoming record purged": (KEY, theirs[1], mine[0]),
        "two records of another writer": (KEY, theirs[0], theirs[1]),
        "two records at another key": (OTHER_KEY, apart[0], apart[1]),
        "a purged record named at another key": (OTHER_KEY, apart[0], mine[0]),
    }
    await _seed_conflicts(ch, sides)
    read = await store.record_ids(ORG, NS, [KEY], ch=ch)  # type: ignore[arg-type]
    assert read == {KEY: set(mine)}
    ids = {KEY: {str(uuid.uuid4())}}
    await store.delete_rows(ORG, NS, [KEY], ids, sorted(read[KEY]), ch=ch)  # type: ignore[arg-type]
    assert await _conflicts_left(ch, sides) == [
        "two records of another writer",
        "two records at another key",
        "a purged record named at another key",
    ]
    assert await _records_left(ch) == dict.fromkeys(RECORD_TABLES, {*theirs, *apart})


class _Cut(Exception):
    """What `_CutCH` raises in place of a statement."""


class _CutCH(clickhouse_local.KeptCH):
    """KeptCH that sends `cut` `DELETE` statements, raises `_Cut` in place of the next
    one, and sends every statement after that."""

    cut: int | None = None

    async def execute(self, sql: str, params: dict[str, Any] | None = None, **kw: Any) -> int:
        if self.cut is not None and sql.startswith("DELETE FROM"):
            if self.cut == 0:
                self.cut = None
                raise _Cut
            self.cut -= 1
        return await super().execute(sql, params, **kw)


async def _purge(ch: clickhouse_local.KeptCH, ids: Mapping[str, Collection[str]]) -> None:
    """The record steps of one purge call of `KEY`: its record ids read from the record
    history, then the deletes."""
    read = await store.record_ids(ORG, NS, [KEY], ch=ch)  # type: ignore[arg-type]
    await store.delete_rows(ORG, NS, [KEY], ids, sorted(read.get(KEY, ())), ch=ch)  # type: ignore[arg-type]


@needs_clickhouse
@pytest.mark.parametrize("cut", range(_STATEMENTS))
async def test_a_purge_repeated_after_a_failed_statement_leaves_no_conflict_row_of_its_record(
    cut: int, tmp_path: Path
) -> None:
    """Each statement of `delete_rows` in turn fails once, after those before it ran, and
    the purge is called again as its caller repeats it: the record ids read again, then
    every delete. Whichever statement failed, the repeat leaves no conflict row naming the
    purged record, and the other writer's conflict row and records stay. At the failure,
    the conflict row is gone only if `loom.memory_records` holds no row of the purged
    record, which a record write at the key would pair its record with. Fails when the
    record history goes before the conflict rows, so that a repeat reads no record id to
    delete them by, and when the conflict rows go before the records."""
    mine, *theirs = (str(uuid.uuid4()) for _ in range(3))
    ids = {KEY: {str(uuid.uuid4())}}
    assert await store.delete_rows(ORG, NS, [KEY], ids, [mine], ch=RecordingCH()) == _STATEMENTS
    ch = _CutCH(tmp_path, *_SETUP)
    await ch.insert(
        "loom.memory_records",
        [_record(KEY, mine), *(_record(KEY, record_id, PERSON) for record_id in theirs)],
    )
    sides = {
        "a purged record": (KEY, mine, theirs[0]),
        "two records of another writer": (KEY, theirs[0], theirs[1]),
    }
    await _seed_conflicts(ch, sides)
    ch.cut = cut
    with pytest.raises(_Cut):
        await _purge(ch, ids)
    if mine in (await _records_left(ch))["loom.memory_records"]:
        assert "a purged record" in await _conflicts_left(ch, sides)
    await _purge(ch, ids)
    assert await _conflicts_left(ch, sides) == ["two records of another writer"]
    assert await _records_left(ch) == dict.fromkeys(RECORD_TABLES, set(theirs))


@needs_clickhouse
async def test_a_derived_purge_deletes_the_conflict_rows_of_a_record_of_any_schema(
    tmp_path: Path,
) -> None:
    """The derived purge takes a writer's records of any schema, and the conflict statement
    names no schema: the conflict row between a person's two records of another schema
    than `decision` goes with them. Fails when the statement reaches decision records
    alone, or when the derived purge sends none."""
    key, schema = "note:b", "ticket"
    mine = [str(uuid.uuid4()) for _ in range(2)]
    ch = clickhouse_local.KeptCH(tmp_path, *_SETUP)
    await ch.insert("loom.memory_records", [_record(key, i, PERSON, schema) for i in mine])
    await ch.insert(CONFLICTS, [_conflict(0, key, *mine, schema=schema)])
    read = await store.record_ids(ORG, NS, [key], identity=PERSON, derived=True, ch=ch)  # type: ignore[arg-type]
    assert read == {key: set(mine)}
    records = sorted(read[key])
    await store.delete_rows(ORG, NS, [key], {}, records, identity=PERSON, derived=True, ch=ch)  # type: ignore[arg-type]
    for table in (CONFLICTS, *RECORD_TABLES):
        assert not await ch.query_all(f"SELECT version FROM {table}"), table

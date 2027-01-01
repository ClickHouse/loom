"""The decision purge's delete of the conflict rows that name a record it deletes: bound
to the record ids the purge read, on either side of the conflict, at the keys it takes,
and sent before the records those ids are read from, in the derived purge for a record of
any schema. The cases that seed rows run `delete_rows` as real SQL on clickhouse-local."""

from __future__ import annotations

import uuid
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


async def test_the_conflicts_of_purged_records_go_by_record_id_before_the_records() -> None:
    """The purge reads its record ids from `loom.memory_record_versions`, so the conflict
    rows naming one go before that table and `loom.memory_records`: a call repeated after
    a failure finds the ids again. The statement binds them on both record id columns, at
    the group's keys. Fails when the purge sends no such statement, binds one side alone,
    or sends it after a record table; and when it sends one with no record id read."""
    ch = RecordingCH()
    sent = await store.delete_rows(ORG, NS, [KEY], {}, ["r2", "r1"], ch=ch)
    deletes = ch.statements(kind="execute")
    assert sent == len(deletes)
    tables = [s.sql.split()[2] for s in deletes]
    assert tables.count(CONFLICTS) == 1
    conflicts = deletes[tables.index(CONFLICTS)]
    for column in ("prior_record_id", "incoming_record_id"):
        assert f"{column} IN {{record_ids:Array(UUID)}}" in conflicts.sql
    assert "memory_key IN {keys:Array(String)}" in conflicts.sql
    assert (conflicts.params["record_ids"], conflicts.params["keys"]) == (["r1", "r2"], [KEY])
    assert all(tables.index(CONFLICTS) < tables.index(t) for t in store._RECORD_TABLES)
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


@needs_clickhouse
async def test_a_purge_deletes_the_conflict_rows_naming_its_records_and_no_other(
    tmp_path: Path,
) -> None:
    """Conflict rows of a kind's records, which name no memory id, at a key where the
    extractor and another writer each hold two records. The purge of the extractor's key
    deletes the row between its two records and each row pairing one of them with the
    other writer's record, as the prior or the incoming one, since each holds a purged
    record's value of the field. The row between the other writer's two records and the
    extractor's row at a key outside the purge stay, as do those records. Fails when a
    conflict row naming a purged record is left once its records are gone, or when the
    purge takes a conflict row that names none."""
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
    # Each conflict row: its key, its prior record and its incoming record.
    sides = {
        "both records purged": (KEY, mine[0], mine[1]),
        "the prior record purged": (KEY, mine[1], theirs[0]),
        "the incoming record purged": (KEY, theirs[1], mine[0]),
        "two records of another writer": (KEY, theirs[0], theirs[1]),
        "two records at another key": (OTHER_KEY, apart[0], apart[1]),
    }
    await ch.insert(CONFLICTS, [_conflict(i, *side) for i, side in enumerate(sides.values())])
    read = await store.record_ids(ORG, NS, [KEY], ch=ch)  # type: ignore[arg-type]
    assert read == {KEY: set(mine)}
    ids = {KEY: {str(uuid.uuid4())}}
    await store.delete_rows(ORG, NS, [KEY], ids, sorted(read[KEY]), ch=ch)  # type: ignore[arg-type]
    left = await ch.query_all(f"SELECT version FROM {CONFLICTS} ORDER BY version")
    assert [list(sides)[int(r["version"])] for r in left] == [
        "two records of another writer",
        "two records at another key",
    ]
    for table in ("loom.memory_records", "loom.memory_record_versions"):
        kept = await ch.query_all(f"SELECT DISTINCT toString(record_id) AS id FROM {table}")
        assert {r["id"] for r in kept} == {*theirs, *apart}, table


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
    for table in (CONFLICTS, "loom.memory_records", "loom.memory_record_versions"):
        assert not await ch.query_all(f"SELECT version FROM {table}"), table

"""memory.record.* end-to-end against real ClickHouse.

GATE: the schema-records loop must actually round-trip — register a schema,
write twice under one memory_key, and read back exactly ONE active row with
the newest values. The unit tests exercise the SQL builder and write-side
validation only; alias shadowing (a hydration alias over `record_id`, the
supersede INSERT..SELECT's `'superseded' AS status` over the
`status = 'active'` predicate) is invisible without a real CH round-trip, because a same-name alias silently empties the result
instead of erroring.

A record rewritten in place (`restamp_records`) is read back the same way: its stored row
column by column and its field rows, and under the Postgres memory authority the head the
query serves, in a case of its own.
"""

from __future__ import annotations

import json
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "sdk" / "python"))
sys.path.insert(0, str(ROOT))

from server.core.ch import get_client  # noqa: E402
from server.core.datetimes import as_aware_utc  # noqa: E402
from server.memory.api.models_records import (  # noqa: E402
    MemoryRecordHistoryInput,
    MemoryRecordQueryInput,
    MemoryRecordWriteInput,
    MemorySchemaRegisterInput,
    RecordFieldInput,
    RecordPredicate,
    SchemaFieldInput,
)
from server.memory.app.records import (  # noqa: E402
    RecordChange,
    handle_memory_record_history,
    handle_memory_record_query,
    handle_memory_record_write,
    handle_memory_schema_register,
    restamp_records,
)
from tests.integration._resources import unique_org  # noqa: E402


@pytest.fixture(autouse=True)
async def _ch_client_connected():
    from server.core.ch import get_client

    ch = get_client()
    await ch.connect()
    yield
    await ch.disconnect()


def _write_input(org: str, ns: str, key: str, status: str, fix_pr: int, **extra: Any):
    return MemoryRecordWriteInput(
        org=org,
        namespace=ns,
        schema_name="flaky_tests",
        memory_key=key,
        agent="records-roundtrip-test",
        fields={
            "test_name": RecordFieldInput(value=key),
            "status": RecordFieldInput(value=status),
            "fix_pr": RecordFieldInput(value=fix_pr),
        },
        **extra,
    )


async def _register(org: str, ns: str) -> None:
    """Register the flaky_tests schema."""
    await handle_memory_schema_register(
        MemorySchemaRegisterInput(
            org=org,
            namespace=ns,
            name="flaky_tests",
            fields=[
                SchemaFieldInput(name="test_name", type="string", required=True),
                SchemaFieldInput(
                    name="status",
                    type="string",
                    required=True,
                    enum_values=["open", "fixed"],
                ),
                SchemaFieldInput(name="fix_pr", type="integer"),
            ],
            created_by="records-roundtrip-test",
        )
    )


async def _register_and_write_twice(org: str, ns: str, key: str) -> tuple[Any, Any]:
    """Register the flaky_tests schema and write `key` open, then fixed."""
    await _register(org, ns)
    first = await handle_memory_record_write(_write_input(org, ns, key, "open", 0))
    second = await handle_memory_record_write(_write_input(org, ns, key, "fixed", 115898))
    return first, second


async def test_record_write_upserts_by_key_and_query_reads_back() -> None:
    org, ns, key = unique_org("records"), "records", "test_storage_flaky_probe"
    first, second = await _register_and_write_twice(org, ns, key)
    assert first.record_id != second.record_id

    # The logical key must resolve to exactly ONE active row — the newest.
    out = await handle_memory_record_query(
        MemoryRecordQueryInput(org=org, namespace=ns, schema_name="flaky_tests")
    )
    assert [r.memory_key for r in out.rows] == [key]
    assert out.rows[0].record_id == second.record_id
    assert out.rows[0].record["status"] == "fixed"
    assert out.rows[0].field_states.get("status") == "value"

    # Exact-string filter: newest value matches, superseded value must not.
    hit = await handle_memory_record_query(
        MemoryRecordQueryInput(
            org=org,
            namespace=ns,
            schema_name="flaky_tests",
            filters={"status": "fixed"},
        )
    )
    assert [r.record_id for r in hit.rows] == [second.record_id]
    stale = await handle_memory_record_query(
        MemoryRecordQueryInput(
            org=org,
            namespace=ns,
            schema_name="flaky_tests",
            filters={"status": "open"},
        )
    )
    assert stale.rows == []

    # Typed predicate over the numeric column.
    num = await handle_memory_record_query(
        MemoryRecordQueryInput(
            org=org,
            namespace=ns,
            schema_name="flaky_tests",
            predicates=[RecordPredicate(field="fix_pr", op="gte", number=115898)],
        )
    )
    assert [r.record_id for r in num.rows] == [second.record_id]

    # The supersede INSERT..SELECT landed: the first record's history holds a
    # row closed by the second write. (Whether the active row is still there
    # depends on merges; see the xfail below.)
    hist = await handle_memory_record_history(
        MemoryRecordHistoryInput(org=org, namespace=ns, record_id=first.record_id)
    )
    assert any(r.valid_to is not None for r in hist.rows), hist.rows


@pytest.mark.destructive
async def test_record_history_keeps_both_versions_after_a_merge(ch_client) -> None:
    org, ns, key = unique_org("records"), "records", "history_after_merge"
    first, _ = await _register_and_write_twice(org, ns, key)
    ch_client.command("OPTIMIZE TABLE loom.memory_records FINAL")
    hist = await handle_memory_record_history(
        MemoryRecordHistoryInput(org=org, namespace=ns, record_id=first.record_id)
    )
    assert len(hist.rows) >= 2, hist.rows


async def test_a_record_past_its_valid_to_is_served_only_about_a_time_inside_it() -> None:
    """A record written with `ttl_seconds` ends that long after its write and is served
    until then. One whose `valid_to` has passed is not served with no time field, but is
    about a world time inside its interval, and the next write of its key takes
    `if_record_version: "absent"` and keeps nothing of it."""
    org, ns = unique_org("records"), "records"
    await _register(org, ns)
    now = datetime.now(UTC).replace(tzinfo=None, microsecond=0)
    held = await handle_memory_record_write(
        _write_input(org, ns, "held", "open", 1, ttl_seconds=3600)
    )
    ended = await handle_memory_record_write(
        _write_input(
            org,
            ns,
            "ended",
            "open",
            2,
            valid_at=now - timedelta(hours=2),
            valid_to=now - timedelta(hours=1),
        )
    )
    query = MemoryRecordQueryInput(org=org, namespace=ns, schema_name="flaky_tests")

    out = await handle_memory_record_query(query)
    assert [r.record_id for r in out.rows] == [held.record_id]
    end = as_aware_utc(out.rows[0].valid_to)
    assert abs(end - (as_aware_utc(now) + timedelta(hours=1))) <= timedelta(seconds=30)
    past = await handle_memory_record_query(
        query.model_copy(update={"as_of": now - timedelta(minutes=90)})
    )
    assert [r.record_id for r in past.rows] == [ended.record_id]

    again = await handle_memory_record_write(
        _write_input(org, ns, "ended", "fixed", 0, if_record_version="absent")
    )
    assert (again.superseded_record_id, again.fold) == ("", {})
    out = await handle_memory_record_query(query)
    assert sorted(r.record_id for r in out.rows) == sorted([held.record_id, again.record_id])


# A stored field row's typed columns: type, text, number, boolean and state.
_FieldRow = tuple[str, str, float, bool, str]


async def _stored(org: str, ns: str, record_id: str) -> tuple[dict[str, Any], dict[str, _FieldRow]]:
    """A record's row as ClickHouse holds it (FINAL), every column, and its field rows by
    field name."""
    params = {"org": org, "ns": ns, "rid": record_id}
    row = await get_client().query_one(
        "SELECT * FROM loom.memory_records FINAL"
        " WHERE org = {org:String} AND namespace = {ns:String} AND record_id = {rid:UUID}",
        params,
    )
    assert row is not None
    fields = await get_client().query_all(
        "SELECT field_name, field_type, value_string, value_number, value_bool, value_state"
        " FROM loom.memory_record_fields FINAL"
        " WHERE org = {org:String} AND namespace = {ns:String} AND record_id = {rid:UUID}",
        params,
    )
    return dict(row), {
        str(f["field_name"]): (
            str(f["field_type"]),
            str(f["value_string"]),
            float(f["value_number"]),
            bool(f["value_bool"]),
            str(f["value_state"]),
        )
        for f in fields
    }


async def test_a_rewritten_record_reads_back_with_every_field_it_was_rewritten_with() -> None:
    """A record written, then rewritten in place with two values changed. ClickHouse's row
    of the record holds the rewritten JSON at a version above the one read and every other
    column as written, its field rows hold the rewritten values in their typed columns,
    and the query serves the same record with the rewritten values. Fails when a rewrite
    drops a column of the stored row, leaves a field row at the value it replaced, or
    serves a value its JSON does not hold."""
    org, ns, key = unique_org("records"), "records", "rewritten_in_place"
    await _register(org, ns)
    written = await handle_memory_record_write(_write_input(org, ns, key, "open", 7))
    row, fields = await _stored(org, ns, written.record_id)
    name = ("string", key, 0.0, False, "value")
    assert json.loads(row["record_json"]) == {"test_name": key, "status": "open", "fix_pr": 7}
    assert fields == {
        "test_name": name,
        "status": ("string", "open", 0.0, False, "value"),
        "fix_pr": ("integer", "7", 7.0, True, "value"),
    }

    rewritten = {"test_name": key, "status": "fixed", "fix_pr": 115898}
    change = RecordChange(rewritten, read_version=int(row["version"]))
    assert await restamp_records(org, ns, "flaky_tests", key, {written.record_id: change}) == 1

    after, fields = await _stored(org, ns, written.record_id)
    moved = ("record_json", "version", "updated_at")
    assert {k: v for k, v in after.items() if k not in moved} == {
        k: v for k, v in row.items() if k not in moved
    }
    assert json.loads(after["record_json"]) == rewritten
    assert int(after["version"]) > int(row["version"])
    assert fields == {
        "test_name": name,
        "status": ("string", "fixed", 0.0, False, "value"),
        "fix_pr": ("integer", "115898", 115898.0, True, "value"),
    }
    out = await handle_memory_record_query(
        MemoryRecordQueryInput(
            org=org, namespace=ns, schema_name="flaky_tests", filters={"status": "fixed"}
        )
    )
    (served,) = out.rows
    assert (served.record_id, served.status) == (written.record_id, "active")
    assert served.record == rewritten
    assert served.field_states == {"test_name": "value", "status": "value", "fix_pr": "value"}
    assert served.version == str(after["version"])


async def test_a_rewritten_record_reads_back_under_the_postgres_authority() -> None:
    """Under the Postgres memory authority a rewrite takes the key's held head before
    ClickHouse's row. The query, which serves the head, serves the same record with the
    rewritten values, each field's state and its other fields as before, at a version
    above the one read, and the head and ClickHouse's row hold the rewritten JSON at that
    version. Fails when a rewrite leaves the head, its field rows or ClickHouse's row at
    the values it replaced."""
    from server.core import pg

    pg.enabled() or pytest.skip("the Postgres authority's record heads")
    org, ns, key = unique_org("records-pg"), "records", "rewritten_in_place"
    await _register(org, ns)
    written = await handle_memory_record_write(_write_input(org, ns, key, "open", 7))
    query = MemoryRecordQueryInput(org=org, namespace=ns, schema_name="flaky_tests")
    (before,) = (await handle_memory_record_query(query)).rows
    assert before.record_id == written.record_id
    assert before.record == {"test_name": key, "status": "open", "fix_pr": 7}

    rewritten = {"test_name": key, "status": "fixed", "fix_pr": 115898}
    change = RecordChange(rewritten, read_version=int(before.version or 0))
    assert await restamp_records(org, ns, "flaky_tests", key, {written.record_id: change}) == 1

    (after,) = (await handle_memory_record_query(query)).rows
    assert after.record == rewritten
    assert after.field_states == {"test_name": "value", "status": "value", "fix_pr": "value"}
    kept = ("record_id", "schema_name", "memory_key", "memory_id", "status", "source_class")
    assert [getattr(after, k) for k in kept] == [getattr(before, k) for k in kept]
    assert (after.valid_to, before.valid_to) == (None, None)
    assert (after.valid_at is None) == (before.valid_at is None)
    if after.valid_at is not None and before.valid_at is not None:
        gap = as_aware_utc(after.valid_at) - as_aware_utc(before.valid_at)
        assert abs(gap) <= timedelta(seconds=1)
    assert int(after.version or 0) > int(before.version or 0)
    head = await pg.fetchrow(
        "SELECT record_json, version FROM loom.records WHERE org = $1 AND namespace = $2", org, ns
    )
    assert (json.loads(head["record_json"]), str(head["version"])) == (rewritten, after.version)
    row, _fields = await _stored(org, ns, written.record_id)
    assert (json.loads(row["record_json"]), str(row["version"])) == (rewritten, after.version)

"""A typed record ends at its `valid_to`: `ttl_seconds` on `memory.record.write` stores it
as the write time plus that many seconds, and memory.record.query serves no record past it,
with no time field and at a record time, while a read about a world time inside its
interval still does; nor does memory.search's records leg. The check of the records whose
writer's row the request may not read keeps judging a record past its end. A record of a
kind takes no `ttl_seconds`, and the query, the search and the kind's writes keep serving
it past its `valid_to`, as the kind's reads do."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from pydantic import ValidationError as ModelError

from server.core import label_scope, pg
from server.core.errors import ValidationError
from server.core.past_time import record_bound_ns
from server.memory.api.models_records import (
    MemoryRecordQueryInput,
    MemoryRecordWriteInput,
    RecordPredicate,
)
from server.memory.app import records
from server.memory.app.retrieval.side_legs import _search_memory_records
from server.memory.domain.record_kinds import KINDS
from server.memory.domain.search_types import SearchQuery
from server.memory.store import ActiveRecord, pg_records, record_query
from tests.unit.clickhouse_local import CLICKHOUSE, LocalCH, ddl, run

_LABEL = label_scope.LabelScope(("notes",))
_TEN_YEARS = 3650 * 86_400
_SCHEMA_ID = "11111111-1111-1111-1111-111111111111"


def _write(**overrides: Any) -> MemoryRecordWriteInput:
    values: dict[str, Any] = {
        "org": "acme",
        "namespace": "notes",
        "schema_name": "contact",
        "memory_key": "k",
        "fields": {"name": {"value": "Ada"}},
        **overrides,
    }
    return MemoryRecordWriteInput(**values)


def _query(**overrides: Any) -> MemoryRecordQueryInput:
    return MemoryRecordQueryInput(
        **{"org": "acme", "namespace": "notes", "schema_name": "contact", **overrides}
    )


@pytest.mark.parametrize("ttl", [60, 3600, _TEN_YEARS])
def test_ttl_seconds_takes_a_minute_to_ten_years(ttl: int) -> None:
    assert _write(ttl_seconds=ttl).ttl_seconds == ttl


@pytest.mark.parametrize("ttl", [-60, 0, 59, _TEN_YEARS + 1])
def test_ttl_seconds_outside_a_minute_to_ten_years_is_refused(ttl: int) -> None:
    with pytest.raises(ModelError):
        _write(ttl_seconds=ttl)


def test_a_write_that_sends_valid_to_and_ttl_seconds_is_refused() -> None:
    """Fails when a write may send both ends: the stored one would depend on which the
    server read first."""
    with pytest.raises(ModelError, match="send valid_to or ttl_seconds, not both"):
        _write(valid_to=datetime(2030, 1, 1), ttl_seconds=60)


def _stored_end(input: MemoryRecordWriteInput, now: datetime) -> datetime | None:
    row = records._record_row(
        input,
        schema_id=_SCHEMA_ID,
        memory_key="k",
        record_id="22222222-2222-2222-2222-222222222222",
        record_json={"name": "Ada"},
        status="active",
        version=1,
        now=now,
        source_class="asserted",
    )
    end: datetime | None = row["valid_to"]
    return end


def test_the_record_written_ends_ttl_seconds_after_the_write() -> None:
    """Fails when `ttl_seconds` stores no end, or another end than the write time plus it;
    a write that sends `valid_to` stores it as sent, and one that sends neither none."""
    now = datetime(2026, 5, 1, 12, 0, 0)
    assert _stored_end(_write(ttl_seconds=90), now) == now + timedelta(seconds=90)
    sent = datetime(2027, 1, 1)
    assert _stored_end(_write(valid_to=sent), now) == sent
    assert _stored_end(_write(), now) is None


_K = record_bound_ns(datetime(2026, 2, 1, tzinfo=UTC))


def _sent_to_postgres(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Each statement a Postgres read sends, answered with no rows."""
    sent: list[str] = []

    async def fetch(sql: str, *args: Any) -> list[dict[str, Any]]:
        sent.append(sql)
        return []

    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(pg, "fetch", fetch)
    return sent


# A head that holds now, or one of a kind's schema, whatever its end.
_HEAD_HOLDS_NOW = (
    "AND ((r.valid_to IS NULL OR r.valid_to > now()) "
    "OR r.schema_name IN ('decision', 'experiment', 'hypothesis', 'requirement'))"
)


async def test_under_postgres_the_head_read_serves_no_head_past_its_valid_to(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the Postgres hydration of memory.record.query serves a head whose
    `valid_to` has passed, or leaves out a kind's: the scan tested the end before this
    read, on ClickHouse's clock."""
    sent = _sent_to_postgres(monkeypatch)
    await pg_records.heads_by_ids("acme", "notes", ["22222222-2222-2222-2222-222222222222"])
    assert _HEAD_HOLDS_NOW in sent[0]


async def test_under_postgres_a_finding_read_serves_no_head_past_its_valid_to(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a links read or a confirmation is served a finding's head whose
    `valid_to` has passed, or when the record write that stored it no longer reads it."""
    sent = _sent_to_postgres(monkeypatch)
    refs = [("notes", "finding", "k")]
    await pg_records.scoped_heads("acme", refs, _LABEL)
    await pg_records.scoped_heads("acme", refs, _LABEL, include_ended=True)
    assert _HEAD_HOLDS_NOW in sent[0] and _HEAD_HOLDS_NOW not in sent[1]


@pytest.mark.parametrize("kind", sorted(KINDS))
def test_a_kind_record_takes_no_ttl_seconds(kind: str) -> None:
    """Fails when memory.record.write stores an end on a record of a kind, whose reads
    serve it whatever its end; one sent with `valid_to` is not refused."""
    with pytest.raises(ValidationError) as refused:
        records._refuse_kind_fields(_write(schema_name=kind, ttl_seconds=60))
    assert (refused.value.extra["reason"], refused.value.extra["field"]) == (
        "field_not_allowed",
        "ttl_seconds",
    )
    records._refuse_kind_fields(_write(schema_name=kind, valid_to=datetime(2020, 1, 1)))


@pytest.mark.parametrize(("schema", "current"), [("contact", False), ("hypothesis", True)])
def test_a_write_is_served_a_kind_record_past_its_valid_to(schema: str, current: bool) -> None:
    """Fails when a write reads a kind's record past its `valid_to` as none, which the
    kind's reads still serve: a hypothesis would lose its stated status, an experiment its
    assessment id, and the kind op would answer that it superseded nothing. Any other
    record past its end reads as none."""
    ended = ActiveRecord(
        "22222222-2222-2222-2222-222222222222",
        None,
        "{}",
        datetime(2020, 1, 1),
        valid_to=datetime(2020, 6, 1),
    )
    served = records._current(_write(schema_name=schema), ended)
    assert served is (ended if current else None)


# ---------------------------------------------------------------- on clickhouse-local

_COLUMNS = (
    "org, namespace, schema_name, memory_key, record_id, status, valid_at, valid_to, version, "
    "record_json"
)
_FIELD_COLUMNS = "org, namespace, schema_name, record_id, field_name, field_type, value_number"


def _rid(n: int) -> str:
    return f"00000000-0000-0000-0000-{n:012d}"


def _at(day: str) -> str:
    return f"toDateTime('{day} 00:00:00', 'UTC')"


def _values(
    n: int,
    valid_to: str,
    version: int = 1,
    valid_at: str = "NULL",
    schema: str = "contact",
) -> str:
    return (
        f"('acme', 'notes', '{schema}', 'k{n}', '{_rid(n)}', 'active', {valid_at}, {valid_to}, "
        f'{version}, \'{{"note": "deploy window"}}\')'
    )


# No end, ended an hour ago, ends in an hour.
_ENDS = ("NULL", "now() - INTERVAL 1 HOUR", "now() + INTERVAL 1 HOUR")


def _records(schema: str) -> list[str]:
    """The setup of records 1 to 3 of `schema`, which end as `_ENDS` gives, each with the
    field `age` at 5."""
    rows = [_values(n, end, schema=schema) for n, end in enumerate(_ENDS, 1)]
    fields = ", ".join(
        f"('acme', 'notes', '{schema}', '{_rid(n)}', 'age', 'number', 5)" for n in (1, 2, 3)
    )
    return [
        ddl("memory_records"),
        ddl("memory_record_fields"),
        f"INSERT INTO loom.memory_records ({_COLUMNS}) VALUES {', '.join(rows)}",
        f"INSERT INTO loom.memory_record_fields ({_FIELD_COLUMNS}) VALUES {fields}",
    ]


@pytest.mark.skipif(CLICKHOUSE is None, reason="needs the clickhouse binary")
@pytest.mark.parametrize(
    "predicates", [[], [RecordPredicate(field="age", op="gt", number=3)]], ids=["scan", "join"]
)
@pytest.mark.parametrize(("schema", "served"), [("contact", [1, 3]), ("hypothesis", [1, 2, 3])])
def test_on_clickhouse_the_query_serves_the_records_that_have_not_ended(
    predicates: list[RecordPredicate], schema: str, served: list[int]
) -> None:
    """A record with no end and one that ends in an hour are served; one that ended an
    hour ago is not, unless its schema is a kind's, whose reads serve it whatever its end.
    The same with a predicate, which joins the field rows."""
    sql, params = record_query._build_record_query(
        _query(schema_name=schema, predicates=predicates), _LABEL
    )
    found = run(_records(schema), sql, params)
    assert sorted(r["record_id"] for r in found) == [_rid(n) for n in served]


@pytest.mark.skipif(CLICKHOUSE is None, reason="needs the clickhouse binary")
@pytest.mark.parametrize(("schema", "served"), [("contact", [1, 4]), ("hypothesis", [1, 2, 3, 4])])
def test_on_clickhouse_a_query_at_a_record_time_serves_the_records_not_ended_then(
    schema: str, served: list[int]
) -> None:
    """At the record time `_K` (the start of 1 February 2026), a record that ended in
    January, or at the second the record time falls in, is not served; one with no end or
    one that ended in March is. A kind's record is served whatever its end, as the query
    with no time field served it then."""
    version = record_bound_ns(datetime(2026, 1, 1, tzinfo=UTC))
    ends = ["NULL", _at("2026-01-15"), _at("2026-02-01"), _at("2026-03-01")]
    rows = [_values(n, end, version, schema=schema) for n, end in enumerate(ends, 1)]
    insert = f"INSERT INTO loom.memory_record_versions ({_COLUMNS}) VALUES {', '.join(rows)}"
    sql, params = record_query._build_record_query_at(_query(schema_name=schema), _K, None, _LABEL)
    found = run([ddl("memory_record_versions"), insert], sql, params)
    assert sorted(r["rid"] for r in found) == [_rid(n) for n in served]


@pytest.mark.skipif(CLICKHOUSE is None, reason="needs the clickhouse binary")
@pytest.mark.parametrize(("schema", "served"), [("contact", [1, 3]), ("hypothesis", [1, 2, 3])])
async def test_on_clickhouse_a_search_serves_the_records_the_query_serves(
    schema: str, served: list[int]
) -> None:
    """Fails when memory.search's records leg serves a hit of a record whose `valid_to`
    has passed, which memory.record.query serves no more, or leaves out a kind's record
    past its end, which every read serves. The leg judges each hit by its writer's memory
    row at the key, which none of these records has."""
    q = SearchQuery(
        org="acme",
        namespace="notes",
        scope="private",
        agent="bot",
        embedding_model="m",
        query_vec=[],
        top_k=10,
        query_text="deploy window",
    )
    hits = await _search_memory_records(LocalCH(ddl("memory"), *_records(schema)), q)
    assert sorted(h.source_resource_id for h in hits) == [_rid(n) for n in served]


@pytest.mark.skipif(CLICKHOUSE is None, reason="needs the clickhouse binary")
@pytest.mark.parametrize(("day", "served"), [("2026-01-15", True), ("2026-01-20", False)])
def test_on_clickhouse_a_read_about_a_world_time_inside_a_records_interval_serves_it(
    day: str, served: bool
) -> None:
    """A record that held from 10 to 20 January, ended before the record time, is served
    about a world time inside that interval and not about its end."""
    version = record_bound_ns(datetime(2026, 1, 1, tzinfo=UTC))
    row = _values(1, _at("2026-01-20"), version, valid_at=_at("2026-01-10"))
    insert = f"INSERT INTO loom.memory_record_versions ({_COLUMNS}) VALUES {row}"
    world = datetime.fromisoformat(f"{day}T00:00:00+00:00")
    sql, params = record_query._build_record_query_at(_query(), _K, world, _LABEL)
    found = run([ddl("memory_record_versions"), insert], sql, params)
    assert [r["rid"] for r in found] == ([_rid(1)] if served else [])


@pytest.mark.skipif(CLICKHOUSE is None, reason="needs the clickhouse binary")
def test_on_clickhouse_the_hidden_check_still_reads_a_record_past_its_valid_to() -> None:
    """Fails when the check of the records whose writer's memory row hides them leaves out
    a record past its end, or leaves it to no label test: memory.record.history and a read
    about a world time inside its interval still serve it, so its writer's row must still
    hide it."""
    rows = [_values(1, "now() - INTERVAL 1 HOUR"), _values(2, "NULL")]
    insert = f"INSERT INTO loom.memory_records ({_COLUMNS}) VALUES {', '.join(rows)}"
    params: dict[str, Any] = {"org": "acme", "ids": [_rid(1), _rid(2)]}
    sql = record_query._RECORD_WRITERS.replace("/*records*/", "record_id IN {ids:Array(UUID)}")
    found = run([ddl("memory_records"), insert], label_scope.fill(sql, _LABEL, params), params)
    assert sorted((r["rid"], bool(r["by_label"])) for r in found) == [
        (_rid(1), True),
        (_rid(2), True),
    ]

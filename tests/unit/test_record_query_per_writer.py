"""memory.record.query at a past time, under a label scope that leaves out a writer's
records (`record_query._build_record_query_at`, `record_history_start`).

A requirement, hypothesis or experiment record is its writer's own: a write supersedes only
that writer's records of the key, so several writers' records of one key stand side by
side, and the query with no time field serves each. About a world time the query serves
the record that applied in each writer's line, as it serves them now. A record carries the
removals of its writer's memory row, so a reader who lacks one of them cannot read it, and
one written before that row took the removal is dropped after the read. A hidden record
drops its writer's line alone, and a record another writer deleted serves nothing in its
own line alone: neither hides the key. Where the record history starts counts the
versions the reader may read alone."""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from server.core import label_scope, pg
from server.core.label_scope import LabelScope
from server.core.past_time import record_bound_ns, resolve_instants
from server.memory.api.models_records import (
    MemoryRecordQueryInput,
    MemoryRecordWriteInput,
    RecordFieldInput,
)
from server.memory.app import past_time, past_time_records
from server.memory.app import records as h
from server.memory.store import record_query, records
from server.settings import settings
from tests.unit.clickhouse_local import CLICKHOUSE, KeptCH, RecordedCH, ddl, view

pytestmark = pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")

ORG, NS, KEY, SCHEMA = "o", "n", "req:x", "requirement"
# A removal the second writer's memory row carries, which the reader does not hold.
REMOVAL = "hr#3:default_label"
LACKING = LabelScope(targets=(NS,), unheld={NS: (REMOVAL,)})
PLAIN = LabelScope(targets=(NS,))
# A world time after every write.
LATER = datetime(2100, 1, 1)


def _writer_row(agent: str, version: int, removals: tuple[str, ...] = ()) -> dict[str, Any]:
    """A version of `agent`'s memory row at the key, carrying `removals`."""
    return {
        "org": ORG,
        "namespace": NS,
        "agent": agent,
        "user_id": "-",
        "session_id": "-",
        "memory_key": KEY,
        "memory_type": SCHEMA,
        "value": '"x is required"',
        "version": version,
        "reach_removed": list(removals),
    }


@pytest.fixture
def kept(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[KeptCH, list[LabelScope]]:
    """`loom.memory` and the record tables on clickhouse-local under the ClickHouse
    authority, the requirement schema, and the label scope every read takes, `reader[0]`."""
    store = KeptCH(
        tmp_path,
        ddl("memory"),
        ddl("memory_records"),
        ddl("memory_record_versions"),
        view("memory_record_versions_mv"),
        ddl("memory_record_fields"),
        ddl("memory_record_conflicts"),
    )
    reader = [PLAIN]

    async def load(org: str, targets: tuple[str, ...] | None) -> LabelScope:
        return replace(reader[0], targets=targets)

    async def schema_by_name(org: str, ns: str, name: str) -> dict[str, Any]:
        return {"schema_id": "11111111-1111-1111-1111-111111111111", "status": "active"}

    async def schema_fields(org: str, ns: str, schema: Any) -> list[dict[str, Any]]:
        field = {"field_type": "string", "required": False, "enum_values": [], "identity": False}
        return [{**field, "field_name": "name"}, {**field, "field_name": "text"}]

    async def no_erasure(*_: Any) -> past_time.Fence:
        return past_time.Fence()

    monkeypatch.setattr(pg, "enabled", lambda: False)
    monkeypatch.setattr(label_scope, "_loader", load)
    monkeypatch.setattr(h, "_schema_by_name", schema_by_name)
    monkeypatch.setattr(h, "_schema_fields", schema_fields)
    monkeypatch.setattr(past_time, "_fence", no_erasure)
    for module in (h, past_time_records):
        monkeypatch.setattr(module, "get_client", lambda: store)
    monkeypatch.setattr("server.core.ch.get_client", lambda: store)
    return store, reader


async def _write(agent: str, text: str) -> str:
    """memory.record.write of the requirement key by `agent`: its record id."""
    fields = {"name": RecordFieldInput(value="x"), "text": RecordFieldInput(value=text)}
    out = await h.handle_memory_record_write(
        MemoryRecordWriteInput(
            org=ORG, namespace=NS, schema_name=SCHEMA, memory_key=KEY, agent=agent, fields=fields
        )
    )
    return str(out.record_id)


async def _served(*, as_of: datetime | None = LATER) -> list[str]:
    """The ids memory.record.query serves of the requirement schema about `as_of`."""
    query = MemoryRecordQueryInput(org=ORG, namespace=NS, schema_name=SCHEMA, as_of=as_of)
    return sorted(r.record_id for r in (await h.handle_memory_record_query(query)).rows)


async def test_another_writers_hidden_record_never_hides_the_key_at_a_world_time(
    kept: tuple[KeptCH, list[LabelScope]],
) -> None:
    """agent-a writes the key's requirement, then agent-b, whose memory row carries the
    removal. Both records stand. A reader of both is served both about a later world time,
    as now; the reader who lacks the removal is served agent-a's, as before agent-b
    wrote. Fails when the key's record is chosen across writers before the label
    condition: agent-b's record is chosen and then hidden, and that reader is served
    nothing. Fails as well when one record is served for the key: a reader of both is
    served agent-b's alone."""
    store, reader = kept
    await store.insert("loom.memory", [_writer_row("agent-a", 1)])
    await store.insert("loom.memory", [_writer_row("agent-b", 1, (REMOVAL,))])
    first = await _write("agent-a", "one")
    reader[0] = LACKING
    without = await _served()
    reader[0] = PLAIN
    second = await _write("agent-b", "two")
    assert await _served() == await _served(as_of=None) == sorted([first, second])
    reader[0] = LACKING
    assert await _served() == without == [first]


async def test_a_writers_hidden_newest_record_drops_its_line_and_brings_back_none(
    kept: tuple[KeptCH, list[LabelScope]],
) -> None:
    """agent-b writes a requirement the reader may read, its memory row then takes the
    removal, and its next record of the key carries it and supersedes the first. The
    hidden record ends agent-b's line for that reader, who is served agent-a's record
    alone. Fails when the label condition applies before each writer's line is chosen:
    agent-b's superseded record, ended by its successor, is chosen in its place and serves
    nothing. Fails as well when the key's record is chosen across writers first."""
    store, reader = kept
    await store.insert("loom.memory", [_writer_row("agent-a", 1), _writer_row("agent-b", 1)])
    first = await _write("agent-a", "one")
    await _write("agent-b", "two")
    await store.insert("loom.memory", [_writer_row("agent-b", 2, (REMOVAL,))])
    newest = await _write("agent-b", "three")
    assert await _served() == sorted([first, newest])
    reader[0] = LACKING
    assert await _served() == [first]


async def test_a_record_written_before_its_writers_row_took_a_removal_drops_its_line_alone(
    kept: tuple[KeptCH, list[LabelScope]],
) -> None:
    """agent-a writes the key's requirement, then agent-b, and agent-b's memory row takes
    the removal after that. agent-b's record carries no removal and passes the label
    condition; the read drops it after, by its writer's row. The reader who lacks the
    removal is served agent-a's about a later world time, as now. Fails when the key's
    record is chosen across writers: agent-b's is chosen, then dropped, and that reader
    is served nothing."""
    store, reader = kept
    await store.insert("loom.memory", [_writer_row("agent-a", 1), _writer_row("agent-b", 1)])
    first = await _write("agent-a", "one")
    second = await _write("agent-b", "two")
    await store.insert("loom.memory", [_writer_row("agent-b", 2, (REMOVAL,))])
    reader[0] = LACKING
    assert await _served() == await _served(as_of=None) == [first]
    reader[0] = PLAIN
    assert await _served() == sorted([first, second])


async def test_another_writers_deleted_record_never_hides_the_key_at_a_world_time(
    kept: tuple[KeptCH, list[LabelScope]],
) -> None:
    """agent-a writes the key's requirement, then agent-b, and agent-b deletes its memory
    row, which closes its record (`records.tombstone_kind_records`). Every reader is
    served agent-a's record about a later world time, as now. Fails when the key's record
    is chosen across writers: agent-b's closed record is chosen, serves nothing, and every
    reader is served nothing."""
    store, _ = kept
    await store.insert("loom.memory", [_writer_row("agent-a", 1), _writer_row("agent-b", 1)])
    first = await _write("agent-a", "one")
    await _write("agent-b", "two")
    deleted = {**_writer_row("agent-b", 2), "tombstoned_at": datetime(2026, 1, 1)}
    await store.insert("loom.memory", [deleted])
    await records.tombstone_kind_records(ORG, NS, [KEY], schema=SCHEMA, version=0, ch=store)
    assert await _served() == await _served(as_of=None) == [first]


# The rows a record write stores for a requirement: agent-a's, written first, and agent-b's,
# written a day later, each as its current row and its one version.
_RECORDS = (
    "record_id, org, namespace, schema_id, schema_name, memory_key, identity_agent, user_id,"
    " session_id, record_json, status, created_at, updated_at, version, reach_removed"
)
_A, _B = "00000000-0000-0000-0000-0000000000a1", "00000000-0000-0000-0000-0000000000b2"
_WRITTEN = (datetime(2026, 1, 1, tzinfo=UTC), datetime(2026, 1, 2, tzinfo=UTC))
_STAMPS = tuple(record_bound_ns(t) for t in _WRITTEN)
_BY = {_A: ("agent-a", 0), _B: ("agent-b", 1)}


def _setup(records: dict[str, tuple[str, ...]]) -> list[str]:
    """The record tables holding each of `records` (agent-a's `_A`, agent-b's `_B`) with
    the removals it carries: those of its writer's memory row."""
    rows = []
    for rid, removals in records.items():
        agent, at = _BY[rid]
        written = _WRITTEN[at].strftime("%Y-%m-%d %H:%M:%S")
        rows.append(
            f"('{rid}', '{ORG}', '{NS}', '11111111-1111-1111-1111-111111111111', '{SCHEMA}',"
            f" '{KEY}', '{agent}', '-', '-', '{{}}', 'active', '{written}', '{written}',"
            f" {_STAMPS[at]}, {list(removals)})"
        )
    values = ", ".join(rows)
    return [
        ddl("memory"),
        ddl("memory_records"),
        ddl("memory_record_versions"),
        ddl("memory_record_fields"),
        f"INSERT INTO loom.memory_record_versions ({_RECORDS}) VALUES {values}",
        f"INSERT INTO loom.memory_records ({_RECORDS}) VALUES {values}",
    ]


async def _query_at(
    monkeypatch: pytest.MonkeyPatch, setup: list[str], **asked: datetime
) -> tuple[Any, list[tuple[str, dict[str, Any]]]]:
    """The reader's memory.record.query at `asked` (`as_of` or `known_as_of`), every
    statement run on clickhouse-local: the answer and the statements with their
    parameters."""
    ch = RecordedCH(*setup)

    async def load(org: str, targets: tuple[str, ...] | None) -> LabelScope:
        return replace(LACKING, targets=targets)

    async def no_erasure(*_: Any) -> past_time.Fence:
        return past_time.Fence()

    monkeypatch.setattr(pg, "enabled", lambda: False)
    monkeypatch.setattr(label_scope, "_loader", load)
    monkeypatch.setattr(past_time, "_fence", no_erasure)
    monkeypatch.setattr(past_time_records, "get_client", lambda: ch)
    monkeypatch.setattr("server.core.ch.get_client", lambda: ch)
    instants = resolve_instants(**asked, now=datetime(2026, 2, 1, tzinfo=UTC))
    assert instants is not None
    query = MemoryRecordQueryInput(org=ORG, namespace=NS, schema_name=SCHEMA)
    out = await past_time_records.query_at(query, instants)
    return out, [(sql, params) for sql, params, _ in ch.answers]


async def test_a_world_time_read_beside_another_writers_hidden_record_sends_what_it_would_without_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The reader's world-time read with agent-b's record, which carries the removal,
    serves agent-a's and sends the statements, with their parameters, that a world
    without agent-b's record sends. Fails when agent-b's record decides the key: nothing
    is served, and the read asks where the record history starts in place of reading the
    served record's head, writer and field states."""
    world = datetime(2026, 1, 5, tzinfo=UTC)
    beside = _setup({_A: (), _B: (REMOVAL,)})
    with_hidden, sent = await _query_at(monkeypatch, beside, as_of=world)
    without, sent_without = await _query_at(monkeypatch, _setup({_A: ()}), as_of=world)
    assert [r.record_id for r in with_hidden.rows] == [r.record_id for r in without.rows] == [_A]
    assert sent == sent_without


async def test_the_history_start_counts_only_the_versions_the_reader_may_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """agent-a's record, which carries the removal, then agent-b's a day later, which the
    reader may read. A record time between the two finds nothing, and the answer says the
    time is before the retained history, with agent-b's write as its start under
    `past_time_retained_from`: what a world without agent-a's record answers. Fails when
    the start is read over every version: agent-a's, written before the time asked, puts
    the start before it."""
    asked = datetime(2026, 1, 1, 12, tzinfo=UTC)
    worlds = (_setup({_A: (REMOVAL,), _B: ()}), _setup({_B: ()}))
    for dated in (False, True):
        monkeypatch.setattr(settings, "past_time_retained_from", dated)
        for setup in worlds:
            out, _ = await _query_at(monkeypatch, setup, known_as_of=asked)
            assert out.rows == []
            assert [g.reason for g in out.coverage.gaps] == ["before_retained_history"]
            assert out.coverage.kinds[0].retained_from == (_WRITTEN[1] if dated else None)


async def test_the_history_start_is_read_under_the_label_condition() -> None:
    """`record_history_start` answers the oldest version a reader may read: agent-a's for
    a reader of every version, agent-b's for one who lacks agent-a's removal. Only the
    read whose condition reads a label column merges versions."""
    ch = RecordedCH(*_setup({_A: (REMOVAL,), _B: ()}))
    assert await record_query.record_history_start(ORG, NS, PLAIN, ch=ch) == _STAMPS[0]
    assert await record_query.record_history_start(ORG, NS, LACKING, ch=ch) == _STAMPS[1]
    (plain, _, _), (lacking, _, _) = ch.answers
    assert "FINAL" not in plain
    assert "FINAL" in lacking and "reach_removed" in lacking

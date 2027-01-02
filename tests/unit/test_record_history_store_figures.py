"""memory.record.history's store figures under the request's label scope.

The history reads every version of a record from `loom.memory_record_versions` by the
namespace's name and the record's id. That table sorts by namespace name before the
record, so once its parts merge, the granule that holds a record's versions at the edge of
the namespace's rows also holds rows of its derived shadow sorted beside them, and the
read takes that granule whole. A condition that reads a label column applies after
`FINAL`, so the read also takes a version of another label set at the record's id. A scope
that leaves out rows of the namespace first judges the record by its writer's memory row:
for a record the reader may not read it reads the record and that row and stops, and for
an unknown id it finds no record and reads the versions. So the rows and statements the
history reads depend on a row the reader is not served. Under any scope its statement also
reads the versions of the record's writer's memory row, to leave out the record of a row
that is `high` in one, so the rows it reads follow a record it does not serve in an org
with no labelled row too. Every request holds its store figures back, decided before the
first statement: the answer is that of a world without the row."""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Iterator
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from server.core import label_scope, pg, request_work
from server.core.label_scope import LabelScope
from server.core.naming import shadow_of
from server.memory.api.models_records import (
    MemoryRecordHistoryInput,
    MemoryRecordWriteInput,
    RecordFieldInput,
)
from server.memory.app import past_time
from server.memory.app import records as h
from tests.unit.clickhouse_local import CLICKHOUSE, KeptCH, ddl, view

pytestmark = pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")

ORG, NS, SCHEMA, KEY = "o", "n", "person", "a:ana"
SHADOW = shadow_of(NS)
# A label set of the derived shadow a reader reads, and one no reader here reads.
READ_SET, UNREAD_SET = 7, 9
PLAIN = LabelScope(targets=(NS,))
SET_READER = LabelScope(targets=(NS,), shadows={SHADOW: (READ_SET,)})
# A removal the writer's memory row at the key takes after the record is written, which a
# reader lacking it does not hold.
REMOVAL = "hr#3:default_label"
LACKING = LabelScope(targets=(NS,), unheld={NS: (REMOVAL,)})
# The record's one version, as the history serves it: its status and city.
SERVED = [("active", "Lima")]


class _Sent(KeptCH):
    """A kept store that records each read it is sent, with its parameters."""

    def __init__(self, path: Path, *setup: str) -> None:
        super().__init__(path, *setup)
        self.sent: list[tuple[str, dict[str, Any]]] = []

    async def query_all(self, sql: str, params: dict[str, Any] | None = None, **kw: Any) -> Any:
        self.sent.append((sql, dict(params or {})))
        return await super().query_all(sql, params, **kw)

    def versions_read(self) -> int:
        """The rows ClickHouse read to answer the last statement sent over the record
        versions."""
        sql, params = [s for s in self.sent if "loom.memory_record_versions" in s[0]][-1]
        return self.rows_read(sql, params)


# A world: its store, the scope every read takes (`reader[0]`), whether the org may hold a
# labelled row (`possible[0]`), and the record's id, empty when none was written.
World = tuple[_Sent, list[LabelScope], list[bool], str]
Build = Callable[..., Awaitable[World]]


@pytest.fixture
def world(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Build]:
    """A function that builds a world on clickhouse-local under the ClickHouse authority:
    with `written`, agent-a's record of the key; with `shadowed`, a version of it above
    its own in the namespace's derived shadow under a set
    no reader here reads, as a republish with that label stores one; with `removed`, the
    writer's memory row at the key takes a removal after the writes. Both record tables'
    parts are then merged. Every read takes the scope `reader[0]`, the org's label check
    answers `possible[0]`, and no erasure runs."""
    reader = [PLAIN]
    possible = [True]

    async def load(org: str, targets: tuple[str, ...] | None) -> LabelScope:
        return replace(reader[0], targets=targets)

    async def labels_possible(org: str) -> bool:
        return possible[0]

    async def schema_by_name(org: str, ns: str, name: str) -> dict[str, Any]:
        return {"schema_id": "11111111-1111-1111-1111-111111111111", "status": "active"}

    async def schema_fields(org: str, ns: str, schema: Any) -> list[dict[str, Any]]:
        field = {"field_type": "string", "required": False, "enum_values": [], "identity": False}
        return [{**field, "field_name": "name"}, {**field, "field_name": "city"}]

    async def no_erasure(*_: Any) -> past_time.Fence:
        return past_time.Fence()

    monkeypatch.setattr(label_scope, "_loader", load)
    monkeypatch.setattr(label_scope, "_labels_possible", labels_possible)
    monkeypatch.setattr(h, "_schema_by_name", schema_by_name)
    monkeypatch.setattr(h, "_schema_fields", schema_fields)
    monkeypatch.setattr(past_time, "_fence", no_erasure)

    async def build(
        name: str, *, written: bool = True, shadowed: bool = False, removed: bool = False
    ) -> World:
        # Written under the ClickHouse authority, whatever an earlier world's reads took.
        monkeypatch.setattr(pg, "enabled", lambda: False)
        path = tmp_path / name
        path.mkdir()
        store = _Sent(
            path,
            ddl("memory"),
            ddl("memory_versions"),
            ddl("memory_records"),
            ddl("memory_record_versions"),
            view("memory_record_versions_mv"),
            ddl("memory_record_fields"),
            ddl("memory_record_conflicts"),
        )
        monkeypatch.setattr(h, "get_client", lambda: store)
        monkeypatch.setattr("server.core.ch.get_client", lambda: store)
        reader[0], possible[0] = PLAIN, True
        await store.insert("loom.memory", [_writer_row(1)])
        record_id = ""
        if written:
            record_id = await _write("Lima")
        if shadowed:
            await store.execute(
                "INSERT INTO loom.memory_records SELECT * REPLACE "
                f"('{SHADOW}' AS namespace, {UNREAD_SET} AS label_set_id, "
                "version + 1 AS version) FROM (SELECT * FROM loom.memory_records FINAL "
                f"WHERE namespace = '{NS}' AND record_id = toUUID('{record_id}'))"
            )
        if removed:
            await store.insert("loom.memory", [_writer_row(2, (REMOVAL,))])
        for table in ("memory_records", "memory_record_versions"):
            await store.execute(f"OPTIMIZE TABLE loom.{table} FINAL")
        store.sent.clear()
        return store, reader, possible, record_id

    yield build


def _writer_row(version: int, removals: tuple[str, ...] = ()) -> dict[str, Any]:
    """A version of agent-a's memory row at the key, carrying `removals`."""
    return {
        "org": ORG,
        "namespace": NS,
        "agent": "agent-a",
        "user_id": "-",
        "session_id": "-",
        "memory_key": KEY,
        "memory_type": SCHEMA,
        "value": '"a person"',
        "version": version,
        "reach_removed": list(removals),
    }


async def _write(city: str) -> str:
    """memory.record.write of the key by agent-a with `city`: its record id."""
    fields = {"name": RecordFieldInput(value="Ana"), "city": RecordFieldInput(value=city)}
    out = await h.handle_memory_record_write(
        MemoryRecordWriteInput(
            org=ORG,
            namespace=NS,
            schema_name=SCHEMA,
            memory_key=KEY,
            agent="agent-a",
            fields=fields,
        )
    )
    return str(out.record_id)


@contextmanager
def _request() -> Iterator[request_work.RequestWork]:
    """An HTTP request's context and its bag, as the transports bind them."""
    with request_work.http_owner({}):
        yield request_work.begin()


async def _history(record_id: str) -> tuple[list[tuple[str, str]], bool]:
    """memory.record.history of `record_id` inside a request: each version's status and
    city, newest first, and whether the request held its store figures back."""
    with _request() as work:
        out = await h.handle_memory_record_history(
            MemoryRecordHistoryInput(org=ORG, namespace=NS, record_id=record_id)
        )
    return [(r.status, str(r.record["city"])) for r in out.rows], work.store_parts_withheld


@pytest.mark.parametrize("scope", [PLAIN, SET_READER], ids=["plain", "a shadow set"])
async def test_a_history_beside_a_shadow_version_holds_its_figures_back(
    world: Build, scope: LabelScope
) -> None:
    """The record's version, read under the plain filter, or under a scope that reads a
    set of the derived shadow and leaves out no row of the namespace. Once the parts merge,
    the granule that holds it also holds the record's version in the shadow under a set
    the reader does not read, and the history reads it with them. In an org that may hold
    a labelled row, the history beside that version answers as beside none, the same
    version, and holds its store figures back, which the rows it read would tell apart.
    Fails when the history keeps its figures, as it did under either scope."""
    answers: dict[bool, Any] = {}
    reads: dict[bool, int] = {}
    for shadowed in (True, False):
        store, reader, _, record_id = await world(f"shadowed-{shadowed}", shadowed=shadowed)
        reader[0] = scope
        answers[shadowed] = await _history(record_id)
        reads[shadowed] = store.versions_read()
    assert answers[True] == answers[False] == (SERVED, True)
    assert reads[True] > reads[False]


async def test_a_history_by_a_reader_who_lacks_a_removal_holds_its_figures_back(
    world: Build,
) -> None:
    """A reader who lacks a removal the writer's memory row took after the record was
    written is served no version of the record, as of an id no record holds. The history
    first judges the record by that row: for the record it reads the record and the row
    and stops, and for an id no record holds it finds none and reads the versions and
    their fields, so the statements it sends tell the two apart. Both requests hold their
    store figures back, and the answers are the same. Fails when the history keeps its
    figures for the unknown id, as it did when only its read of the writer's row held them
    back: the figures were then there for the unknown id and missing for the record."""
    answers: dict[bool, Any] = {}
    sent: dict[bool, list[str]] = {}
    record_id = ""
    for written in (True, False):
        store, reader, _, written_id = await world(
            f"written-{written}", written=written, removed=written
        )
        record_id = written_id or record_id
        reader[0] = LACKING
        answers[written] = await _history(record_id)
        sent[written] = [sql for sql, _ in store.sent]
    assert answers[True] == answers[False] == ([], True)
    assert sent[True] != sent[False]


async def test_a_history_in_an_org_with_no_labelled_row_holds_its_figures_back(
    world: Build,
) -> None:
    """In an org that holds no labelled row, the history under the plain filter and for a
    reader of a shadow's set holds its store figures back, as in any other org: its
    statement reads the versions of the record's writer's memory row whatever the org
    holds. Fails when the history decides its figures by the org's label state, and keeps
    them under the plain filter there."""
    _, reader, possible, record_id = await world("unlabelled")
    possible[0] = False
    assert await _history(record_id) == (SERVED, True)
    reader[0] = SET_READER
    assert await _history(record_id) == (SERVED, True)


def _postgres_heads(monkeypatch: pytest.MonkeyPatch, hidden: list[dict[str, Any]]) -> list[str]:
    """The Postgres authority, whose statements answer `hidden`, the heads the request may
    not read: the statements sent."""
    sent: list[str] = []

    async def fetch(sql: str, *args: Any) -> list[dict[str, Any]]:
        sent.append(sql)
        return hidden

    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(pg, "fetch", fetch)
    return sent


async def test_under_postgres_a_history_by_a_reader_who_lacks_a_removal_holds_its_figures_back(
    world: Build, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Under the Postgres authority the history judges the record by its head there
    (`pg_records.hidden_heads`), one Postgres statement whatever the id. For a record
    whose head the reader may not read it then sends ClickHouse nothing, and for an id no
    record holds it reads the versions and their fields, which answer no row, so the
    authority is asked nothing more. Both requests hold their store figures back, and the
    answers are the same. Fails when the history keeps its figures, which then tell the
    two apart by their ClickHouse part, or when it asks the authority of a head before
    its ClickHouse statement answered a row."""
    answers: dict[bool, Any] = {}
    sent: dict[bool, tuple[int, list[str]]] = {}
    record_id = ""
    for written in (True, False):
        store, reader, _, written_id = await world(f"postgres-{written}", written=written)
        record_id = written_id or record_id
        postgres = _postgres_heads(monkeypatch, [{"rid": record_id}] if written else [])
        reader[0] = LACKING
        answers[written] = await _history(record_id)
        sent[written] = (len(postgres), [sql for sql, _ in store.sent])
    assert answers[True] == answers[False] == ([], True)
    assert sent[True][0] == sent[False][0] == 1
    assert sent[True][1] == [] and sent[False][1] != []

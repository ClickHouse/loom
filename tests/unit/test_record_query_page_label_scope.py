"""memory.record.query's page under a label scope that leaves out rows of the namespace by
their removals.

A record write stores the removals of its writer's memory row at the key, and a removal
that row takes after the write leaves the stored record as it was: while the record is its
key's active record, memory.record.query serves none of it to a reader who lacks that
removal, now and at a past time. A record whose current row is sent again with a removal
at a version above the one a past-time read takes, as a republish raises a head under the
Postgres authority, is not served at that time either. The query judges both in its
statement, before its `LIMIT`, so a page beside such a record is a full page of the
records the reader reads, and the page, its `truncated`, the statements sent and the store
figures held back are those of a namespace that never held the record."""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Iterator
from contextlib import contextmanager
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from server.core import label_scope, pg, request_work
from server.core.label_scope import LabelScope
from server.memory.api.models_records import (
    MemoryRecordQueryInput,
    MemoryRecordWriteInput,
    RecordFieldInput,
)
from server.memory.app import past_time, past_time_records
from server.memory.app import records as h
from server.memory.store import pg_records
from tests.unit.clickhouse_local import CLICKHOUSE, KeptCH, ddl, view

pytestmark = pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")

ORG, NS, SCHEMA = "o", "n", "person"
# The keys of the records every reader reads, written in this order, and the key of the
# record kept from the reader, written last, so it heads the page of a reader of every row.
SHOWN, HIDDEN = ("b:1", "b:2", "b:3"), "a:hidden"
# A removal the hidden key's writer's row or its record takes after the record is written,
# which the reader lacking it does not hold.
REMOVAL = "hr#3:default_label"
LACKING = LabelScope(targets=(NS,), unheld={NS: (REMOVAL,)})
# A reader whose removals could not be read, who holds another label's holder alone: a row
# is read only when every removal it carries is one of a holder the reader holds.
UNREAD = LabelScope(targets=(NS,), summary_unread=True, allowed=frozenset({"ops#1"}))
PLAIN = LabelScope(targets=(NS,))
# A world time after every write.
LATER = datetime(2100, 1, 1, tzinfo=UTC)
# How far above its version the hidden record's current row is sent again with the
# removal: past every record time the test reads at.
RAISED_BY = 10**15

# How the hidden key's record is kept from the reader: by its writer's memory row, which
# takes the removal after the write; or by its current row, sent again with the removal at
# a version above the one a past-time read takes.
HOW = ("writer's row", "current row raised")
# The reads: with no time field, at a record time after every write, about a world time.
READS = ("now", "known_as_of", "as_of")
# The pages of one, of two and of every record a reader who may not read the hidden key's
# record is served, with `truncated`, and with its store figures held back.
SHOWN_PAGES = [
    (["b:3"], True, True),
    (["b:3", "b:2"], True, True),
    (["b:3", "b:2", "b:1"], False, True),
]


def _writer_row(agent: str, key: str, version: int, removals: tuple[str, ...] = ()) -> dict:
    """A version of `agent`'s memory row at `key`, carrying `removals`."""
    return {
        "org": ORG,
        "namespace": NS,
        "agent": agent,
        "user_id": "-",
        "session_id": "-",
        "memory_key": key,
        "memory_type": SCHEMA,
        "value": '"a person"',
        "version": version,
        "reach_removed": list(removals),
    }


class _Sent(KeptCH):
    """A kept store that records each read it is sent, with its parameters."""

    def __init__(self, path: Path, *setup: str) -> None:
        super().__init__(path, *setup)
        self.sent: list[tuple[str, dict[str, Any]]] = []

    async def query_all(self, sql: str, params: dict[str, Any] | None = None, **kw: Any) -> Any:
        self.sent.append((sql, dict(params or {})))
        return await super().query_all(sql, params, **kw)


# A world: its store and the scope every read takes (`reader[0]`).
World = tuple[_Sent, list[LabelScope]]
Build = Callable[..., Awaitable[World]]


@pytest.fixture
def world(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Build]:
    """A function that builds a world on clickhouse-local under the ClickHouse authority:
    agent-b's records of the shown keys, each written a second after the last, and with
    `hidden` one of `HOW`, agent-a's record of the hidden key a second later, then kept from
    a reader who lacks the removal that way. Every read takes the scope `reader[0]`, and no
    erasure runs."""
    reader = [PLAIN]

    async def load(org: str, targets: tuple[str, ...] | None) -> LabelScope:
        return replace(reader[0], targets=targets)

    async def schema_by_name(org: str, ns: str, name: str) -> dict[str, Any]:
        return {"schema_id": "11111111-1111-1111-1111-111111111111", "status": "active"}

    async def schema_fields(org: str, ns: str, schema: Any) -> list[dict[str, Any]]:
        field = {"field_type": "string", "required": False, "enum_values": [], "identity": False}
        return [{**field, "field_name": "name"}, {**field, "field_name": "city"}]

    async def no_erasure(*_: Any) -> past_time.Fence:
        return past_time.Fence()

    monkeypatch.setattr(pg, "enabled", lambda: False)
    monkeypatch.setattr(label_scope, "_loader", load)
    monkeypatch.setattr(h, "_schema_by_name", schema_by_name)
    monkeypatch.setattr(h, "_schema_fields", schema_fields)
    monkeypatch.setattr(past_time, "_fence", no_erasure)

    async def build(name: str, *, hidden: str) -> World:
        path = tmp_path / name
        path.mkdir()
        store = _Sent(
            path,
            ddl("memory"),
            ddl("memory_records"),
            ddl("memory_record_versions"),
            view("memory_record_versions_mv"),
            ddl("memory_record_fields"),
            ddl("memory_record_conflicts"),
        )
        for module in (h, past_time_records):
            monkeypatch.setattr(module, "get_client", lambda: store)
        monkeypatch.setattr("server.core.ch.get_client", lambda: store)
        # Each write a second after the last, so the page's order is the order written.
        written = iter(datetime(2026, 1, 1) + timedelta(seconds=s) for s in range(100))
        monkeypatch.setattr(h, "naive_utc_now", lambda: next(written))
        reader[0] = PLAIN
        writers = [_writer_row("agent-b", key, 1) for key in SHOWN]
        await store.insert("loom.memory", [*writers, _writer_row("agent-a", HIDDEN, 1)])
        for key in SHOWN:
            await _write("agent-b", key)
        if hidden:
            record_id = await _write("agent-a", HIDDEN)
        if hidden == "writer's row":
            await store.insert("loom.memory", [_writer_row("agent-a", HIDDEN, 2, (REMOVAL,))])
        elif hidden == "current row raised":
            await store.execute(
                "INSERT INTO loom.memory_records SELECT * REPLACE "
                f"(['{REMOVAL}'] AS reach_removed, version + {RAISED_BY} AS version) "
                f"FROM loom.memory_records FINAL WHERE record_id = toUUID('{record_id}')"
            )
        store.sent.clear()
        return store, reader

    yield build


async def _write(agent: str, key: str) -> str:
    """memory.record.write of `key` by `agent`: its record id."""
    fields = {"name": RecordFieldInput(value="Ana"), "city": RecordFieldInput(value="Lima")}
    out = await h.handle_memory_record_write(
        MemoryRecordWriteInput(
            org=ORG, namespace=NS, schema_name=SCHEMA, memory_key=key, agent=agent, fields=fields
        )
    )
    return str(out.record_id)


@contextmanager
def _request() -> Iterator[request_work.RequestWork]:
    """An HTTP request's context and its bag, as the transports bind them."""
    with request_work.http_owner({}):
        yield request_work.begin()


async def _query(read: str, limit: int) -> tuple[list[str], bool, bool]:
    """memory.record.query of the schema as `read` asks, inside a request: the keys of
    its page, whether it is truncated, and whether the request held its store figures
    back."""
    asked: dict[str, Any] = {}
    if read == "known_as_of":
        asked["known_as_of"] = datetime.now(UTC)
    elif read == "as_of":
        asked["as_of"] = LATER
    query = MemoryRecordQueryInput(org=ORG, namespace=NS, schema_name=SCHEMA, limit=limit, **asked)
    with _request() as work:
        out = await h.handle_memory_record_query(query)
    return [r.memory_key for r in out.rows], out.truncated, work.store_parts_withheld


async def _pages(read: str) -> list[tuple[list[str], bool, bool]]:
    """The query's page of one, of two, and of every record."""
    return [await _query(read, 1), await _query(read, 2), await _query(read, 50)]


def _shapes(store: _Sent) -> list[tuple[str, list[str]]]:
    """Each statement sent, with the names of its parameters: a record's id differs from
    one world to the other."""
    return [(sql, sorted(params)) for sql, params in store.sent]


@pytest.mark.parametrize("scope", [LACKING, UNREAD], ids=["lacking", "removals unread"])
@pytest.mark.parametrize("how", HOW)
@pytest.mark.parametrize("read", READS)
async def test_a_page_beside_a_record_the_reader_may_not_read_is_a_full_page(
    world: Build, read: str, how: str, scope: LabelScope
) -> None:
    """agent-a's record of the hidden key, written after the shown keys' records, heads the
    page of a reader of every row. Kept from the reader by its writer's row or by its
    current row, it is served to that reader by no read, and each page answers as in a
    world where agent-a never wrote the key: the newest shown records, as many as asked,
    with `truncated` set while more follow, by the same statements with the same
    parameters, the store figures held back. Fails when the read drops the record after
    its `LIMIT`: a page of one is empty and says more follow, a page of two holds one
    record, and a read at a past time that serves nothing asks where the record history
    starts."""
    answers: dict[str, list[Any]] = {}
    statements: dict[str, list[Any]] = {}
    for hidden in (how, ""):
        store, reader = await world(f"hidden-{bool(hidden)}", hidden=hidden)
        reader[0] = scope
        answers[hidden] = await _pages(read)
        statements[hidden] = _shapes(store)
    assert answers[how] == answers[""] == SHOWN_PAGES
    assert statements[how] == statements[""]


@pytest.mark.parametrize("how", HOW)
@pytest.mark.parametrize("read", READS)
async def test_a_reader_who_holds_the_removal_is_served_the_record_first(
    world: Build, read: str, how: str
) -> None:
    """The reader of every row is served agent-a's record at the head of each page, beside
    the shown ones, with `truncated` set while more follow. Its read sends the statement it
    sends with no label in the namespace, which reads no memory row, and keeps the
    request's store figures."""
    store, _ = await world("plain", hidden=how)
    assert await _pages(read) == [
        ([HIDDEN], True, False),
        ([HIDDEN, "b:3"], True, False),
        ([HIDDEN, "b:3", "b:2", "b:1"], False, False),
    ]
    assert not any("loom.memory FINAL" in sql for sql, _ in store.sent)


@pytest.mark.parametrize("read", ("now", "known_as_of"))
async def test_under_postgres_the_query_waits_for_the_writers_rows_first(
    world: Build, read: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Under the Postgres authority ClickHouse's copy of a writer's memory row trails its
    commit, so a reader who lacks a removal waits at the namespace's delivery barrier for
    memory rows before the query's statement, which judges the records by those rows; a
    barrier that refuses answers 503 PROJECTION_BEHIND with no statement sent. A reader who
    lacks none waits at no barrier. Fails when the statement is sent without the wait: a
    writer's row whose removal is not published yet leaves its record on the page."""
    from server.memory.app.pg_admission import ProjectionBehindError
    from server.memory.app.search import pg_validation

    store, reader = await world("pg", hidden="writer's row")
    events: list[str] = []
    behind = False

    async def admit(org: str, namespaces: list[str], **_: Any) -> bool:
        events.append(f"barrier {org} {namespaces}")
        if behind:
            raise ProjectionBehindError("a memory row is not in ClickHouse yet")
        return False

    async def no_heads(*_: Any) -> tuple[list[dict[str, Any]], dict[str, Any]]:
        return [], {}

    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(pg_validation, "admit_review_rows", admit)
    monkeypatch.setattr(pg_records, "heads_by_ids", no_heads)
    reader[0] = LACKING
    await _query(read, 2)
    assert events[0] == f"barrier {ORG} {[NS]}"
    assert "loom.memory FINAL" in store.sent[0][0]
    events.clear()
    store.sent.clear()
    reader[0] = PLAIN
    await _query(read, 2)
    assert events == [] and store.sent
    store.sent.clear()
    behind = True
    reader[0] = LACKING
    with pytest.raises(ProjectionBehindError):
        await _query(read, 2)
    assert events == [f"barrier {ORG} {[NS]}"] and store.sent == []

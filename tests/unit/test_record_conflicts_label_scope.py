"""memory.record.conflicts under a label scope that leaves out rows of the namespace by
their removals.

A conflict row quotes the values of the two records its fold compared and carries no
label columns. A record write stores the removals of its writer's memory row at the key,
and a removal that row takes after the write leaves the stored record as it was: while
the record is its key's active record, memory.record.query and memory.record.history
serve none of it to a reader who lacks that removal (`record_query.hidden_records`). A
record sent again with a label, as `loom reconcile` and the record relabel send one under
the Postgres authority, carries the removal itself. So memory.record.conflicts serves a
conflict row only when the request reads both of its records, by their own label and by
their writers' rows: a reader who lacks the removal, or whose removals could not be read,
is answered as if the records had never been written, the page, its `truncated` and the
statements sent alike, with its store figures held back. A reader who holds it is served
the row as before, with its figures."""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Iterator
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from server.core import label_scope, pg, request_work
from server.core.label_scope import LabelScope
from server.memory.api.models_records import (
    MemoryRecordConflictsInput,
    MemoryRecordHistoryInput,
    MemoryRecordQueryInput,
    MemoryRecordWriteInput,
    RecordFieldInput,
)
from server.memory.app import records as h
from tests.unit.clickhouse_local import CLICKHOUSE, KeptCH, ddl, view

pytestmark = pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")

ORG, NS, SCHEMA = "o", "n", "person"
# The key whose records the reader may not both read, and a key the reader reads. The
# first sorts first, so among conflicts detected in the same second the hidden one heads
# the page.
HIDDEN_KEY, SHOWN_KEY = "a:hidden", "b:shown"
# A removal the hidden key's writer's row or one of its records takes after the records
# are written, which the reader lacking it does not hold.
REMOVAL = "hr#3:default_label"
LACKING = LabelScope(targets=(NS,), unheld={NS: (REMOVAL,)})
# A reader whose removals could not be read, who holds another label's holder alone: a
# row is read only when every removal it carries is one of a holder the reader holds.
UNREAD = LabelScope(targets=(NS,), summary_unread=True, allowed=frozenset({"ops#1"}))
PLAIN = LabelScope(targets=(NS,))
SHOWN = [(SHOWN_KEY, "city", "Oslo", "Bergen")]
BOTH = [(HIDDEN_KEY, "city", "Lima", "Quito"), *SHOWN]

# How one of the hidden key's two records is kept from the reader, with whether
# memory.record.history then serves the earlier (superseded) record and the later
# (active) one: by its writer's memory row, which takes the removal after the records are
# written and hides the active record; or by the record's own rows, every version sent
# again with the removal, of the active record or of the superseded one.
HOW = {
    "writer's row": (True, False),
    "active record's own label": (True, False),
    "superseded record's own label": (False, True),
}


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


async def _relabel(store: KeptCH, record_id: str) -> None:
    """Send every stored row of `record_id` again at its version with the removal, as a
    republish sends a record with a label: both record tables keep the last row inserted
    of a version under FINAL. The current row's insert copies it into the versions too."""
    for table in ("loom.memory_records", "loom.memory_record_versions"):
        await store.execute(
            f"INSERT INTO {table} SELECT * REPLACE (['{REMOVAL}'] AS reach_removed) "
            f"FROM {table} FINAL WHERE record_id = toUUID('{record_id}')"
        )


class _Sent(KeptCH):
    """A kept store that records each read it is sent, with its parameters."""

    def __init__(self, path: Path, *setup: str) -> None:
        super().__init__(path, *setup)
        self.sent: list[tuple[str, dict[str, Any]]] = []

    async def query_all(self, sql: str, params: dict[str, Any] | None = None, **kw: Any) -> Any:
        self.sent.append((sql, dict(params or {})))
        return await super().query_all(sql, params, **kw)


# A world: its store, the scope every read takes (`reader[0]`), and the hidden key's
# superseded and active record ids, empty with no record of the key.
World = tuple[_Sent, list[LabelScope], tuple[str, ...]]
Build = Callable[..., Awaitable[World]]


@pytest.fixture
def world(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Build]:
    """A function that builds a world on clickhouse-local under the ClickHouse authority:
    agent-b's record of the shown key written twice with another city and, with `hidden`
    one of `HOW`, agent-a's of the hidden key written so too, then one of its records kept
    from a reader who lacks the removal that way. Every read takes the scope `reader[0]`."""
    reader = [PLAIN]

    async def load(org: str, targets: tuple[str, ...] | None) -> LabelScope:
        return replace(reader[0], targets=targets)

    async def schema_by_name(org: str, ns: str, name: str) -> dict[str, Any]:
        return {"schema_id": "11111111-1111-1111-1111-111111111111", "status": "active"}

    async def schema_fields(org: str, ns: str, schema: Any) -> list[dict[str, Any]]:
        field = {"field_type": "string", "required": False, "enum_values": [], "identity": False}
        return [{**field, "field_name": "name"}, {**field, "field_name": "city"}]

    monkeypatch.setattr(pg, "enabled", lambda: False)
    monkeypatch.setattr(label_scope, "_loader", load)
    monkeypatch.setattr(h, "_schema_by_name", schema_by_name)
    monkeypatch.setattr(h, "_schema_fields", schema_fields)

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
        monkeypatch.setattr(h, "get_client", lambda: store)
        monkeypatch.setattr("server.core.ch.get_client", lambda: store)
        reader[0] = PLAIN
        await store.insert(
            "loom.memory",
            [_writer_row("agent-a", HIDDEN_KEY, 1), _writer_row("agent-b", SHOWN_KEY, 1)],
        )
        await _write("agent-b", SHOWN_KEY, "Oslo")
        await _write("agent-b", SHOWN_KEY, "Bergen")
        records: tuple[str, ...] = ()
        if hidden:
            records = (
                await _write("agent-a", HIDDEN_KEY, "Lima"),
                await _write("agent-a", HIDDEN_KEY, "Quito"),
            )
        if hidden == "active record's own label":
            await _relabel(store, records[1])
        elif hidden == "superseded record's own label":
            await _relabel(store, records[0])
        else:
            await store.insert("loom.memory", [_writer_row("agent-a", HIDDEN_KEY, 2, (REMOVAL,))])
        store.sent.clear()
        return store, reader, records

    yield build


async def _write(agent: str, key: str, city: str) -> str:
    """memory.record.write of `key` by `agent` with `city`: its record id."""
    fields = {"name": RecordFieldInput(value="Ana"), "city": RecordFieldInput(value=city)}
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


async def _conflicts(limit: int, **filters: Any) -> tuple[list[Any], bool, bool]:
    """memory.record.conflicts of the namespace inside a request: each row's key, field
    and two values, whether the page is truncated, and whether the request held its store
    figures back."""
    with _request() as work:
        out = await h.handle_memory_record_conflicts(
            MemoryRecordConflictsInput(org=ORG, namespace=NS, limit=limit, **filters)
        )
    rows = [(r.memory_key, r.field_name, r.prior_value, r.incoming_value) for r in out.rows]
    return rows, out.truncated, work.store_parts_withheld


async def _answers() -> list[tuple[list[Any], bool, bool]]:
    """The conflicts of the namespace whole, as a page of one, of the schema and open, and
    of each key."""
    return [
        await _conflicts(50),
        await _conflicts(1),
        await _conflicts(50, schema_name=SCHEMA, open_only=True),
        await _conflicts(50, memory_key=HIDDEN_KEY),
        await _conflicts(50, schema_name=SCHEMA, memory_key=SHOWN_KEY),
    ]


async def _history_serves(record_id: str) -> bool:
    """Whether memory.record.history serves a version of `record_id`."""
    history = MemoryRecordHistoryInput(org=ORG, namespace=NS, record_id=record_id)
    return bool((await h.handle_memory_record_history(history)).rows)


@pytest.mark.parametrize("scope", [LACKING, UNREAD], ids=["lacking", "removals unread"])
@pytest.mark.parametrize("how", list(HOW))
async def test_a_conflict_of_a_record_the_reader_may_not_read_answers_as_never_written(
    world: Build, how: str, scope: LabelScope
) -> None:
    """agent-a's record of the hidden key folded over its earlier one and recorded the
    city that changed; then one of the two records was kept from the reader, by the
    writer's row or by its own label, so memory.record.history serves that one no more,
    and memory.record.query serves the key only while its active record is readable.
    memory.record.conflicts answers as in a world where agent-a never wrote the key: the
    shown key's conflict alone, whole, as a page of one and filtered by schema, by the
    open ones and by each key, with the same `truncated`, the same statements and its store
    figures held back. Fails when the conflict read serves the hidden key's row, whose two
    cities include content another record read keeps from that reader, and which a page
    of one then holds in place of the shown key's, or when it judges only the record the
    row's fold wrote."""
    answers: dict[str, list[Any]] = {}
    statements: dict[str, list[Any]] = {}
    for hidden in (how, ""):
        store, reader, records = await world(f"hidden-{bool(hidden)}", hidden=hidden)
        reader[0] = scope
        if hidden:
            assert [await _history_serves(r) for r in records] == list(HOW[how])
        query = MemoryRecordQueryInput(org=ORG, namespace=NS, schema_name=SCHEMA)
        served = [r.memory_key for r in (await h.handle_memory_record_query(query)).rows]
        assert (HIDDEN_KEY in served) == bool(hidden and HOW[hidden][1])
        store.sent.clear()
        answers[hidden] = await _answers()
        statements[hidden] = list(store.sent)
    shown = (SHOWN, False, True)
    assert answers[how] == answers[""] == [shown, shown, shown, ([], False, True), shown]
    assert statements[how] == statements[""]


@pytest.mark.parametrize("how", list(HOW))
async def test_a_reader_who_holds_the_removal_is_served_both_conflicts(
    world: Build, how: str
) -> None:
    """The reader of every row is served the hidden key's conflict beside the shown one's,
    newest first and by key, a page of one holds the hidden key's and says more follow,
    and each key's filter keeps its own. The read sends the statement it sends with no
    label in the namespace, one that reads the conflict rows alone, and keeps the
    request's store figures."""
    store, _, _ = await world("plain", hidden=how)
    assert await _answers() == [
        (BOTH, False, False),
        (BOTH[:1], True, False),
        (BOTH, False, False),
        (BOTH[:1], False, False),
        (SHOWN, False, False),
    ]
    assert all("loom.memory_records" not in sql for sql, _ in store.sent)


async def test_under_postgres_the_conflicts_wait_for_the_writers_rows_first(
    world: Build, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Under the Postgres authority ClickHouse's copy of a writer's memory row trails its
    commit, so a reader who lacks a removal waits at the namespace's delivery barrier for
    memory rows before the conflict read, which judges the records by those rows; a
    barrier that refuses answers 503 PROJECTION_BEHIND with no statement sent. A reader
    who lacks none waits at no barrier. Fails when the statement is sent without the wait:
    a writer's row whose removal is not published yet leaves its record's conflict
    served."""
    from server.memory.app.pg_admission import ProjectionBehindError
    from server.memory.app.search import pg_validation

    store, reader, _ = await world("pg", hidden="writer's row")
    events: list[str] = []
    behind = False

    async def admit(org: str, namespaces: list[str], **_: Any) -> bool:
        events.append(f"barrier {org} {namespaces}")
        if behind:
            raise ProjectionBehindError("a memory row is not in ClickHouse yet")
        return False

    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(pg_validation, "admit_review_rows", admit)
    reader[0] = LACKING
    assert (await _conflicts(50))[0] == SHOWN
    assert events == [f"barrier {ORG} {[NS]}"] and len(store.sent) == 1
    events.clear()
    reader[0] = PLAIN
    assert (await _conflicts(50))[0] == BOTH
    assert events == []
    store.sent.clear()
    behind = True
    reader[0] = LACKING
    with pytest.raises(ProjectionBehindError):
        await _conflicts(50)
    assert events == [f"barrier {ORG} {[NS]}"] and store.sent == []

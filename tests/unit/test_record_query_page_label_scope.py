"""memory.record.query's page under a label scope whose condition reads a label column.

A record write stores the removals of its writer's memory row at the key, and a removal
that row takes after the write leaves the stored record as it was: while the record is its
key's active record, memory.record.query serves none of it to a reader who lacks that
removal, now and at a past time. A record whose current row is sent again with a removal,
or under a label set of the derived shadow the reader does not read, at a version above the
one a past-time read takes, as a republish raises a head with its writer's label under the
Postgres authority, is not served at that time either. The query judges both in its
statement, before its `LIMIT`, so a page beside such a record is a full page of the
records the reader reads, and the page, its `truncated`, where the record history starts,
the statements sent and the store figures held back are those of a namespace that never
held the record."""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Iterator
from contextlib import contextmanager
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from fastapi import HTTPException

from server.auth import reach
from server.core import label_scope, pg, request_work
from server.core.label_scope import LabelScope
from server.core.naming import shadow_of
from server.core.past_time import bound_time, record_bound_ns
from server.memory.api.models_records import (
    MemoryRecordQueryInput,
    MemoryRecordQueryOutput,
    MemoryRecordWriteInput,
    RecordFieldInput,
)
from server.memory.app import past_time, past_time_records
from server.memory.app import records as h
from server.memory.store import pg_records
from server.memory.store.rows import version_time
from server.settings import settings
from tests.unit.clickhouse_local import CLICKHOUSE, KeptCH, ddl, view

pytestmark = pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")

ORG, NS, SCHEMA = "o", "n", "person"
SHADOW = shadow_of(NS)
# The keys of the records every reader reads, and the key of the record kept from the
# reader, written last, so it heads the page of a reader of every row, or first, so it is
# the namespace's oldest.
SHOWN, HIDDEN = ("b:1", "b:2", "b:3"), "a:hidden"
# A removal the hidden key's writer's row or its record takes after the record is written,
# which the reader lacking it does not hold.
REMOVAL = "hr#3:default_label"
LACKING = LabelScope(targets=(NS,), unheld={NS: (REMOVAL,)})
# A reader whose removals could not be read, who holds another label's holder alone: a row
# is read only when every removal it carries is one of a holder the reader holds.
UNREAD = LabelScope(targets=(NS,), summary_unread=True, allowed=frozenset({"ops#1"}))
PLAIN = LabelScope(targets=(NS,))
# Two label sets of the derived shadow: a reader of set A alone leaves out none of the
# namespace's own rows (`LabelScope.narrows` is false) and reads label columns.
SET_A, SET_B = 7, 8
READS_A = LabelScope(targets=(NS,), shadows={SHADOW: (SET_A,)})
READS_BOTH = LabelScope(targets=(NS,), shadows={SHADOW: (SET_A, SET_B)})
# A world time after every write.
LATER = datetime(2100, 1, 1, tzinfo=UTC)
# How far above its version the hidden record's current row is sent again: past every
# record time the test reads at.
RAISED_BY = 10**15

# How the hidden key's record is kept from the reader: by its writer's memory row, which
# takes the removal after the write; by its current row, sent again with the removal at a
# version above the one a past-time read takes; or, the record moved to the derived shadow
# under set A, by its current row sent again under set B at such a version.
HOW = ("writer's row", "current row raised", "current row moved")
# Each reader kept from the hidden key's record, how it is kept, and a reader who reads it.
CASES = [
    pytest.param(LACKING, "writer's row", PLAIN, id="lacking-writer's row"),
    pytest.param(LACKING, "current row raised", PLAIN, id="lacking-current row raised"),
    pytest.param(UNREAD, "writer's row", PLAIN, id="removals unread-writer's row"),
    pytest.param(UNREAD, "current row raised", PLAIN, id="removals unread-current row raised"),
    pytest.param(READS_A, "current row moved", READS_BOTH, id="one shadow set-current row moved"),
]
# The reads: with no time field, at a record time after every write, about a world time.
READS = ("now", "known_as_of", "as_of")
# The pages of one, of two and of every record a reader who may not read the hidden key's
# record is served, with `truncated`, and with its store figures held back.
SHOWN_PAGES = [
    (["b:3"], True, True),
    (["b:3", "b:2"], True, True),
    (["b:3", "b:2", "b:1"], False, True),
]


def _writer_row(
    agent: str, key: str, version: int, removals: tuple[str, ...] = ()
) -> dict[str, Any]:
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
    `hidden` one of `HOW`, agent-a's record of the hidden key a second later, or a second
    before them with `first`, then kept from a reader that way. Every read takes the scope
    `reader[0]`, the org's label check answers that it holds no labelled row, whatever an
    earlier test installed, and no erasure runs."""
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

    async def no_labelled_row(org: str) -> bool:
        return False

    monkeypatch.setattr(label_scope, "_loader", load)
    monkeypatch.setattr(label_scope, "_labels_possible", no_labelled_row)
    monkeypatch.setattr(h, "_schema_by_name", schema_by_name)
    monkeypatch.setattr(h, "_schema_fields", schema_fields)
    monkeypatch.setattr(past_time, "_fence", no_erasure)

    async def build(name: str, *, hidden: str, first: bool = False) -> World:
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
        for module in (h, past_time_records):
            monkeypatch.setattr(module, "get_client", lambda: store)
        monkeypatch.setattr("server.core.ch.get_client", lambda: store)
        # Each write a second after the last, so the page's order is the order written.
        written = iter(datetime(2026, 1, 1) + timedelta(seconds=s) for s in range(100))
        monkeypatch.setattr(h, "naive_utc_now", lambda: next(written))
        reader[0] = PLAIN
        writers = [_writer_row("agent-b", key, 1) for key in SHOWN]
        await store.insert("loom.memory", [*writers, _writer_row("agent-a", HIDDEN, 1)])
        record_id = await _write("agent-a", HIDDEN) if hidden and first else ""
        for key in SHOWN:
            await _write("agent-b", key)
        if hidden and not first:
            record_id = await _write("agent-a", HIDDEN)
        if hidden == "writer's row":
            await store.insert("loom.memory", [_writer_row("agent-a", HIDDEN, 2, (REMOVAL,))])
        elif hidden == "current row raised":
            await _send_again(store, record_id, NS, f"['{REMOVAL}'] AS reach_removed")
        elif hidden == "current row moved":
            await _move_to_shadow(store, record_id)
            await _send_again(store, record_id, SHADOW, f"{SET_B} AS label_set_id")
        store.sent.clear()
        return store, reader

    yield build


async def _write(agent: str, key: str, user_id: str = "-") -> str:
    """memory.record.write of `key` by `agent`, filed under `user_id`: its record id."""
    fields = {"name": RecordFieldInput(value="Ana"), "city": RecordFieldInput(value="Lima")}
    out = await h.handle_memory_record_write(
        MemoryRecordWriteInput(
            org=ORG,
            namespace=NS,
            schema_name=SCHEMA,
            memory_key=key,
            agent=agent,
            user_id=user_id,
            fields=fields,
        )
    )
    return str(out.record_id)


async def _send_again(store: _Sent, record_id: str, namespace: str, changed: str) -> None:
    """The current row of `record_id` in `namespace` sent again with `changed` at
    `RAISED_BY` above its version, its version history taking the row too. The row is
    chosen in an inner query, since a column `REPLACE` names is its new value outside it."""
    await store.execute(
        f"INSERT INTO loom.memory_records SELECT * REPLACE ({changed}, "
        f"version + {RAISED_BY} AS version) FROM (SELECT * FROM loom.memory_records FINAL "
        f"WHERE namespace = '{namespace}' AND record_id = toUUID('{record_id}'))"
    )


async def _move_to_shadow(store: _Sent, record_id: str) -> None:
    """`record_id`'s rows moved from the namespace to its derived shadow under set A at
    the same version, as the shadow holds a record of one of its label sets."""
    await store.execute(
        f"INSERT INTO loom.memory_records SELECT * REPLACE ('{SHADOW}' AS namespace, "
        f"{SET_A} AS label_set_id) FROM (SELECT * FROM loom.memory_records FINAL "
        f"WHERE namespace = '{NS}' AND record_id = toUUID('{record_id}'))"
    )
    for table in ("memory_records", "memory_record_versions"):
        await store.execute(
            f"ALTER TABLE loom.{table} DELETE WHERE namespace = '{NS}' "
            f"AND record_id = toUUID('{record_id}') SETTINGS mutations_sync = 2"
        )


@contextmanager
def _request() -> Iterator[request_work.RequestWork]:
    """An HTTP request's context and its bag, as the transports bind them."""
    with request_work.http_owner({}):
        yield request_work.begin()


async def _answer(read: str, limit: int, **asked: Any) -> tuple[MemoryRecordQueryOutput, bool]:
    """memory.record.query of the schema as `read` asks, inside a request: its answer, and
    whether the request held its store figures back."""
    if read == "known_as_of":
        asked.setdefault("known_as_of", datetime.now(UTC))
    elif read == "as_of":
        asked["as_of"] = LATER
    query = MemoryRecordQueryInput(org=ORG, namespace=NS, schema_name=SCHEMA, limit=limit, **asked)
    with _request() as work:
        out = await h.handle_memory_record_query(query)
    return out, work.store_parts_withheld


async def _query(read: str, limit: int) -> tuple[list[str], bool, bool]:
    """The keys of the query's page as `read` asks, whether it is truncated, and whether
    the request held its store figures back."""
    out, withheld = await _answer(read, limit)
    return [r.memory_key for r in out.rows], out.truncated, withheld


async def _pages(read: str) -> list[tuple[list[str], bool, bool]]:
    """The query's page of one, of two, and of every record."""
    return [await _query(read, 1), await _query(read, 2), await _query(read, 50)]


def _shapes(store: _Sent) -> list[tuple[str, list[str]]]:
    """Each statement sent, with the names of its parameters: a record's id differs from
    one world to the other."""
    return [(sql, sorted(params)) for sql, params in store.sent]


@pytest.mark.parametrize(("scope", "how", "holder"), CASES)
@pytest.mark.parametrize("read", READS)
async def test_a_page_beside_a_record_the_reader_may_not_read_is_a_full_page(
    world: Build, read: str, scope: LabelScope, how: str, holder: LabelScope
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


@pytest.mark.parametrize(("scope", "how", "holder"), CASES)
@pytest.mark.parametrize("read", READS)
async def test_a_reader_who_may_read_the_record_is_served_it_first(
    world: Build, read: str, scope: LabelScope, how: str, holder: LabelScope
) -> None:
    """A reader who holds the removal, or reads both of the shadow's sets, is served
    agent-a's record at the head of each page, beside the shown ones, with `truncated` set
    while more follow, and its read sends no statement that reads a writer's memory row.
    Each request holds its store figures back, a reader of the namespace's rows alone
    included, while the org's label check answers that it holds no labelled row, as the
    world's does."""
    store, reader = await world("holder", hidden=how)
    reader[0] = holder
    assert await _pages(read) == [
        ([HIDDEN], True, True),
        ([HIDDEN, "b:3"], True, True),
        ([HIDDEN, "b:3", "b:2", "b:1"], False, True),
    ]
    assert not any("loom.memory FINAL" in sql for sql, _ in store.sent)


@pytest.mark.parametrize("read", READS)
async def test_a_plain_reader_holds_its_figures_back_whatever_the_org_holds(
    world: Build, read: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A reader whose condition is the plain namespace filter reads by the namespace's
    name, and once the table's parts merge, a granule at the edge of the namespace's rows
    can hold rows of a derived shadow sorted beside it; under any condition the statement
    also reads the versions of the records' writers' memory rows
    (`record_writers.writer_high`). So the request holds its store figures back, whatever
    the page holds, in an org that may hold a labelled row
    (`label_scope.may_hold_labelled_rows`) and in one that holds none. Fails when the
    record query decides the figures by `LabelScope.narrows` or by the org's label
    state."""
    await world("plain-figures", hidden="")
    possible: list[bool] = [True]

    async def labels_possible(org: str) -> bool:
        return possible[0]

    monkeypatch.setattr(label_scope, "_labels_possible", labels_possible)
    assert await _query(read, 2) == (["b:3", "b:2"], True, True)
    possible[0] = False
    assert await _query(read, 2) == (["b:3", "b:2"], True, True)


# A user an unfinished user erasure names, and the key of the record filed under them.
ERASED, ERASED_KEY = "u-erased", "c:erased"


@pytest.mark.parametrize("read", ("known_as_of", "as_of"))
async def test_under_an_erasure_a_past_time_page_beside_the_hidden_record_is_full(
    world: Build, read: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """While a user erasure is unfinished, a reader who lacks the removal agent-a's
    writer's row took is served at a past time the shown records alone: the erasure's
    user's record, written last, is left out when the statement is sent again
    (`record_query._unfenced`, `past_time.unfenced_read`), and the hidden record in both
    readings (`_read_now`), so the page is full and `truncated` set while more follow.
    The second reading carries the fence term beside the writers' judgement and its
    settings (`_WRITER_SETTINGS`), and the store runs it. Fails when the fenced statement
    drops either term, or when ClickHouse cannot parse the three together."""
    store, reader = await world("fenced", hidden="writer's row")
    await _write("agent-c", ERASED_KEY, user_id=ERASED)
    reader[0] = LACKING

    async def fenced(*_: Any) -> past_time.Fence:
        return past_time.Fence(users=frozenset({ERASED}))

    monkeypatch.setattr(past_time, "_fence", fenced)
    store.sent.clear()
    assert await _query(read, 2) == (["b:3", "b:2"], True, True)
    pages = [sql for sql, _ in store.sent if "AS valid_basis" in sql]
    assert len(pages) == 2
    first, again = pages
    assert "lowerUTF8(user_id)" not in first
    for term in ("lowerUTF8(user_id)", "record_id IN (", "use_index_for_in_with_subqueries"):
        assert term in again


async def _first_version(store: _Sent, keys: tuple[str, ...]) -> int:
    """The oldest version stamp of the records of `keys`, wherever they are held."""
    rows = await store.query_all(
        "SELECT min(version) AS v FROM loom.memory_record_versions "
        "WHERE memory_key IN {keys:Array(String)}",
        {"keys": list(keys)},
    )
    return int(rows[0]["v"])


async def _start_answer(
    asked: datetime, first_shown: int
) -> tuple[list[str], bool, list[str], bool]:
    """A query at the record time `asked`: the keys of its page, `truncated`, the reasons
    of its gaps, and whether the record history starts at the first shown record."""
    out, _ = await _answer("known_as_of", 50, known_as_of=asked)
    assert out.coverage is not None and out.coverage.kinds
    reasons = sorted(str(g.reason) for g in out.coverage.gaps)
    starts_at_shown = out.coverage.kinds[0].retained_from == bound_time(first_shown)
    return [r.memory_key for r in out.rows], out.truncated, reasons, starts_at_shown


@pytest.mark.parametrize(("scope", "how", "holder"), CASES)
async def test_the_record_history_starts_at_the_oldest_record_the_reader_reads(
    world: Build,
    scope: LabelScope,
    how: str,
    holder: LabelScope,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """agent-a's record of the hidden key, written before the shown keys' records, is the
    namespace's oldest. Under `past_time_retained_from`, a read at a record time after it
    and before the shown records serves the reader nothing and answers as in a world where
    agent-a never wrote the key: the time asked is before the record history the reader is
    served (`before_retained_history`), which starts at the first shown record, by the
    same statements. A reader who may read the record is served it, and the history starts
    there. Fails when where the history starts counts a version of a record the reader is
    never served: the gap is missing and the history starts at agent-a's record."""
    monkeypatch.setattr(settings, "past_time_retained_from", True)
    answers: dict[str, Any] = {}
    statements: dict[str, list[Any]] = {}
    for hidden in (how, ""):
        store, reader = await world(f"first-{bool(hidden)}", hidden=hidden, first=True)
        first_shown = await _first_version(store, SHOWN)
        # The last microsecond before the first shown record's.
        asked = version_time(first_shown).replace(tzinfo=UTC) - timedelta(microseconds=1)
        if hidden:
            assert record_bound_ns(asked) >= await _first_version(store, (HIDDEN,))
        store.sent.clear()
        reader[0] = scope
        answers[hidden] = await _start_answer(asked, first_shown)
        statements[hidden] = _shapes(store)
        if hidden:
            reader[0] = holder
            keys, _, reasons, starts_at_shown = await _start_answer(asked, first_shown)
            assert keys == [HIDDEN]
            assert "before_retained_history" not in reasons and not starts_at_shown
    keys, truncated, reasons, starts_at_shown = answers[""]
    assert keys == [] and not truncated and starts_at_shown
    assert "before_retained_history" in reasons
    assert answers[how] == answers[""]
    assert statements[how] == statements[""]


@pytest.mark.parametrize(("scope", "how", "holder"), CASES)
async def test_an_audience_read_beside_the_record_is_a_full_page(
    world: Build, scope: LabelScope, how: str, holder: LabelScope
) -> None:
    """For an audience that narrows the read, the query serves the records written for no
    one user that both the caller and the audience read: beside agent-a's record, kept
    from them, each page holds the newest shown records, as many as asked, with
    `truncated`, the coverage and the statements of a world where agent-a never wrote the
    key, the store figures held back. Fails when the audience's read drops the record
    after its `LIMIT`."""
    group = reach.Audience("group", name="g", sent="group:g")
    answers: dict[str, list[Any]] = {}
    statements: dict[str, list[Any]] = {}
    for hidden in (how, ""):
        store, reader = await world(f"audience-{bool(hidden)}", hidden=hidden)
        reader[0] = scope
        answers[hidden] = []
        with reach.bound(reach.Reach(org=ORG, audience=group), metered=False):
            for limit in (1, 2, 50):
                out, withheld = await _answer("now", limit)
                assert out.coverage is not None
                keys = [r.memory_key for r in out.rows]
                legs = [(leg.leg, leg.state, leg.reason, leg.hits) for leg in out.coverage.legs]
                answers[hidden].append((keys, out.truncated, withheld, legs))
        statements[hidden] = _shapes(store)
    assert answers[how] == answers[""]
    assert [answer[:3] for answer in answers[""]] == SHOWN_PAGES
    assert statements[how] == statements[""]


def _pg_barrier(monkeypatch: pytest.MonkeyPatch, behind: list[bool]) -> list[str]:
    """The Postgres authority, its delivery barrier noting each wait and refusing while
    `behind[0]`: the waits noted."""
    from server.memory.app.pg_admission import ProjectionBehindError
    from server.memory.app.search import pg_validation

    events: list[str] = []

    async def admit(org: str, namespaces: list[str], **_: Any) -> bool:
        events.append(f"barrier {org} {namespaces}")
        if behind[0]:
            raise ProjectionBehindError("a memory row is not in ClickHouse yet")
        return False

    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(pg_validation, "admit_review_rows", admit)
    return events


@pytest.mark.parametrize("read", ("now", "known_as_of"))
async def test_under_postgres_the_query_waits_for_the_writers_rows_first(
    world: Build, read: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Under the Postgres authority ClickHouse's copy of a writer's memory row trails its
    commit, so a reader who lacks a removal waits at the namespace's delivery barrier for
    memory rows before the query's statement, which judges the records by those rows; a
    barrier that refuses answers 503 PROJECTION_BEHIND with no statement sent. A reader who
    lacks none waits at no barrier. The authority holds no head here, of a record or, as
    `high`, of a writer's memory row. Fails when the statement is sent without the wait:
    a writer's row whose removal is not published yet leaves its record on the page."""
    from server.memory.app.pg_admission import ProjectionBehindError

    async def no_heads(*_: Any) -> tuple[list[dict[str, Any]], dict[str, Any]]:
        return [], {}

    async def no_high_head(*_: Any) -> set[Any]:
        return set()

    store, reader = await world("pg", hidden="writer's row")
    behind = [False]
    events = _pg_barrier(monkeypatch, behind)
    monkeypatch.setattr(pg_records, "heads_by_ids", no_heads)
    monkeypatch.setattr(pg_records, "high_writers", no_high_head)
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
    behind[0] = True
    reader[0] = LACKING
    with pytest.raises(ProjectionBehindError):
        await _query(read, 2)
    assert events == [f"barrier {ORG} {[NS]}"] and store.sent == []


@pytest.mark.parametrize("read", ("now", "known_as_of"))
async def test_under_postgres_a_malformed_query_is_refused_before_any_wait(
    world: Build, read: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A query whose filter names no field a record can hold answers 400 BAD_FIELD_NAME
    before the barrier, so a reader who lacks a removal is told of the malformed query, not
    made to wait or refused with 503 PROJECTION_BEHIND. Fails when the read waits before
    its statement is built."""
    _, reader = await world("malformed", hidden="")
    events = _pg_barrier(monkeypatch, [True])
    reader[0] = LACKING
    query = MemoryRecordQueryInput(
        org=ORG, namespace=NS, schema_name=SCHEMA, filters={"no field": "x"}
    )
    if read == "known_as_of":
        query = query.model_copy(update={"known_as_of": datetime.now(UTC)})
    with pytest.raises(HTTPException) as refused:
        await h.handle_memory_record_query(query)
    detail = refused.value.detail
    assert refused.value.status_code == 400
    assert isinstance(detail, dict) and detail["code"] == "BAD_FIELD_NAME"
    assert events == []


async def test_under_postgres_a_page_hydrated_from_the_heads_is_a_full_page(
    world: Build, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Under the Postgres authority a query with no time field hydrates its page from the
    records' heads, which leave out a head whose writer's row the reader may not read. The
    statement judged the records by ClickHouse's copy of those rows after the barrier, so
    the heads are asked for the shown records alone, and each page is the full page of a
    world where agent-a never wrote the key. Fails when the statement keeps agent-a's
    record and the heads drop it after the `LIMIT`."""
    asked: list[str] = []
    hidden_ids: set[str] = set()

    async def heads(
        org: str, namespace: str, ids: list[str]
    ) -> tuple[list[dict[str, Any]], dict[str, Any]]:
        asked.extend(ids)
        rows = await store.query_all(
            "SELECT toString(record_id) AS rid, schema_name, memory_key, "
            "toString(memory_id) AS mid, record_json, valid_at, valid_to, updated_at, "
            "toString(version) AS version, source_class FROM loom.memory_records FINAL "
            "WHERE record_id IN {ids:Array(UUID)} AND status = 'active' "
            "ORDER BY updated_at DESC",
            {"ids": list(ids)},
        )
        return [dict(r) for r in rows if str(r["rid"]) not in hidden_ids], {}

    pages: dict[str, list[Any]] = {}
    waits: dict[str, list[str]] = {}
    # Whether the heads were asked for any record, and for which of agent-a's.
    heads_asked: dict[str, tuple[bool, list[str]]] = {}
    for hidden in ("writer's row", ""):
        store, reader = await world(f"heads-{bool(hidden)}", hidden=hidden)
        found = await store.query_all(
            "SELECT toString(record_id) AS rid FROM loom.memory_records "
            "WHERE memory_key = {key:String}",
            {"key": HIDDEN},
        )
        hidden_ids = {str(r["rid"]) for r in found}
        events = _pg_barrier(monkeypatch, [False])
        monkeypatch.setattr(pg_records, "heads_by_ids", heads)
        reader[0] = LACKING
        asked.clear()
        pages[hidden] = await _pages("now")
        waits[hidden] = events
        heads_asked[hidden] = (bool(asked), sorted(hidden_ids & set(asked)))
    assert pages["writer's row"] == pages[""] == SHOWN_PAGES
    assert heads_asked["writer's row"] == heads_asked[""] == (True, [])
    assert waits["writer's row"] == waits[""] == [f"barrier {ORG} {[NS]}"] * 3

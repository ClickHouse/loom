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
the row as before. The conflict read leaves out a record whose user an erasure's fence
holds, as memory.record.query at a past time does: its conflict rows answer as never
written to every reader. So does a record the decision extractor wrote while an erasure
of a person's words whose decisions reach the namespace is unfinished, as
memory.record.query at a past time and a read of memory at a past time leave out what the
extractor wrote then: the erasure purges the extractor's decisions that quote the person,
records and conflict rows with them. Under any scope the statement also leaves out a row
that quotes the record of a memory whose row is `high` in any version, so every conflict
read reads the namespace's records, whose merged granule can hold records of the derived
shadow sorted beside them, and the versions of their writers' rows under the namespace's
name and its shadow's. It holds the store figures back under a scope whose condition
reads a label column and, in an org that may hold a labelled row, under the plain filter."""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Iterator
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from server.core import label_scope, pg, request_work
from server.core.errors import BackendUnavailableError
from server.core.label_scope import LabelScope
from server.core.naming import shadow_of
from server.memory.api.models_records import (
    MemoryRecordConflictsInput,
    MemoryRecordHistoryInput,
    MemoryRecordQueryInput,
    MemoryRecordWriteInput,
    RecordFieldInput,
)
from server.memory.app import past_time
from server.memory.app import records as h
from server.memory.domain.lineage import EXTRACTOR_AGENT
from tests.unit.clickhouse_local import (
    CLICKHOUSE,
    NEWER_CAPITAL,
    KeptCH,
    assert_folds_apart,
    ddl,
    view,
)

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
# Two users an erasure's fence holds, as the ledger's reading names them, lowercased in
# Python, and as a record of the hidden key stores them: one with a capital letter past
# ASCII, and one whose id starts with U+A7DC, a capital ClickHouse's `lowerUTF8` lowers
# and a Python whose Unicode data lacks it keeps. Then the users of the hidden key's
# earlier and later record when one or both are such a user's, with nothing else kept
# from any reader.
ERASED, ERASED_NEWER = "Émile", f"{NEWER_CAPITAL}mile"
FENCE = past_time.Fence(users=frozenset({ERASED.lower(), ERASED_NEWER.lower()}))
ERASED_SIDES = {
    "earlier record": (ERASED, "-"),
    "later record": ("-", ERASED),
    "both records": (ERASED, ERASED),
    "later record, newer capital": ("-", ERASED_NEWER),
}
# The hidden key's records written under the decision extractor's agent, with nothing
# kept from any reader, by the user and session each is written for: for none, the
# extractor's own, and for a user or a session, which are not the extractor's. Then the
# fence of an unfinished erasure of a person's words whose decisions reach the namespace,
# which holds the extractor's rows and no user.
EXTRACTED = "extractor's records"
UNDER_EXTRACTORS_AGENT = {
    EXTRACTED: ("-", "-"),
    "extractor's agent for a user": ("u1", "-"),
    "extractor's agent for a session": ("-", "s1"),
}
SPEAKER = past_time.Fence(extractor=True)
# The namespace's derived shadow, a label set of it a reader reads, and one no reader here
# reads, under which the shadow holds a record of another key. The shadow's name sorts
# right after the namespace's, so once a part merges, the granule at the edge of the
# namespace's records holds that record beside them.
SHADOW = shadow_of(NS)
READ_SET, UNREAD_SET = 7, 9
SET_READER = LabelScope(targets=(NS,), shadows={SHADOW: (READ_SET,)})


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


def _shadow_record() -> dict[str, Any]:
    """A current record of another key in the namespace's derived shadow, under the label
    set no reader here reads."""
    return {
        "record_id": "22222222-2222-2222-2222-222222222222",
        "org": ORG,
        "namespace": SHADOW,
        "schema_id": "11111111-1111-1111-1111-111111111111",
        "schema_name": SCHEMA,
        "memory_key": "c:labelled",
        "identity_agent": "agent-c",
        "record_json": '{"name": "Ana", "city": "Rome"}',
        "label_set_id": UNREAD_SET,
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
    """A kept store that records each read it is sent, with its parameters, and stands for
    the erasure ledger: `fences` are the fences its readings answer in turn, the last one
    again past them and none when empty, and `fence_reads` how many reads the store had
    been sent at each reading."""

    def __init__(self, path: Path, *setup: str) -> None:
        super().__init__(path, *setup)
        self.sent: list[tuple[str, dict[str, Any]]] = []
        self.fences: list[past_time.Fence] = []
        self.fence_reads: list[int] = []

    def fence(self) -> past_time.Fence:
        self.fence_reads.append(len(self.sent))
        if not self.fences:
            return past_time.Fence()
        return self.fences[min(len(self.fence_reads), len(self.fences)) - 1]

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
    from a reader who lacks the removal that way; with `hidden` one of `ERASED_SIDES`,
    agent-a's records of the hidden key written for those users, and nothing kept from any
    reader; with `hidden` one of `UNDER_EXTRACTORS_AGENT`, the records of the hidden key
    written under the extractor's agent for that user and session in place of agent-a's,
    and nothing kept from any reader. Every read takes the scope `reader[0]`, and the
    erasure ledger is the store's (`_Sent.fence`)."""
    reader = [PLAIN]
    stores: list[_Sent] = []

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

    async def erasure_fence(org: str, namespace: str, started_s: int) -> past_time.Fence:
        return stores[-1].fence()

    monkeypatch.setattr(past_time, "_fence", erasure_fence)

    async def build(name: str, *, hidden: str) -> World:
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
        stores.append(store)
        reader[0] = PLAIN
        agent = EXTRACTOR_AGENT if hidden in UNDER_EXTRACTORS_AGENT else "agent-a"
        await store.insert(
            "loom.memory",
            [_writer_row(agent, HIDDEN_KEY, 1), _writer_row("agent-b", SHOWN_KEY, 1)],
        )
        await _write("agent-b", SHOWN_KEY, "Oslo")
        await _write("agent-b", SHOWN_KEY, "Bergen")
        records: tuple[str, ...] = ()
        if hidden:
            user, session = UNDER_EXTRACTORS_AGENT.get(hidden, ("-", "-"))
            users = ERASED_SIDES.get(hidden, (user, user))
            records = (
                await _write(agent, HIDDEN_KEY, "Lima", user=users[0], session=session),
                await _write(agent, HIDDEN_KEY, "Quito", user=users[1], session=session),
            )
        if hidden == "active record's own label":
            await _relabel(store, records[1])
        elif hidden == "superseded record's own label":
            await _relabel(store, records[0])
        elif hidden not in (*ERASED_SIDES, *UNDER_EXTRACTORS_AGENT):
            await store.insert("loom.memory", [_writer_row("agent-a", HIDDEN_KEY, 2, (REMOVAL,))])
        store.sent.clear()
        return store, reader, records

    yield build


async def _write(agent: str, key: str, city: str, *, user: str = "-", session: str = "-") -> str:
    """memory.record.write of `key` by `agent` for `user` in `session` with `city`: its
    record id."""
    fields = {"name": RecordFieldInput(value="Ana"), "city": RecordFieldInput(value=city)}
    out = await h.handle_memory_record_write(
        MemoryRecordWriteInput(
            org=ORG,
            namespace=NS,
            schema_name=SCHEMA,
            memory_key=key,
            agent=agent,
            user_id=user,
            session_id=session,
            fields=fields,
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
    label in the namespace, which judges no record by a label, and, with no org check
    installed, keeps the request's store figures."""
    store, _, _ = await world("plain", hidden=how)
    assert await _answers() == [
        (BOTH, False, False),
        (BOTH[:1], True, False),
        (BOTH, False, False),
        (BOTH[:1], False, False),
        (SHOWN, False, False),
    ]
    assert all(" AND incoming_record_id IN (" not in sql for sql, _ in store.sent)


async def test_under_postgres_the_conflicts_wait_for_the_writers_rows_first(
    world: Build, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Under the Postgres authority ClickHouse's copy of a writer's memory row trails its
    commit, so a reader who lacks a removal waits at the namespace's delivery barrier for
    memory rows before the conflict read, which judges the records by those rows; a
    barrier that refuses answers 503 PROJECTION_BEHIND with no statement sent. A reader
    who lacks none waits at no barrier. The page is then judged by the memory heads the
    authority holds of the writers of the records it quotes, read by a second statement,
    none of them `high` here. Fails when the statement is sent without the wait: a
    writer's row whose removal is not published yet leaves its record's conflict
    served."""
    from server.memory.app.pg_admission import ProjectionBehindError
    from server.memory.app.search import pg_validation
    from server.memory.store import pg_records

    store, reader, _ = await world("pg", hidden="writer's row")
    events: list[str] = []
    behind = False

    async def admit(org: str, namespaces: list[str], **_: Any) -> bool:
        events.append(f"barrier {org} {namespaces}")
        if behind:
            raise ProjectionBehindError("a memory row is not in ClickHouse yet")
        return False

    async def no_high_head(org: str, namespace: str, keys: Any) -> set[Any]:
        return set()

    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(pg_validation, "admit_review_rows", admit)
    monkeypatch.setattr(pg_records, "high_writers", no_high_head)
    reader[0] = LACKING
    assert (await _conflicts(50))[0] == SHOWN
    # The conflict rows, then the writers of the records the page quotes.
    assert events == [f"barrier {ORG} {[NS]}"] and len(store.sent) == 2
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


@pytest.mark.parametrize("scope", [PLAIN, LACKING], ids=["plain", "lacking"])
@pytest.mark.parametrize("side", list(ERASED_SIDES))
async def test_a_conflict_of_a_record_whose_user_an_erasure_fences_answers_as_never_written(
    world: Build, side: str, scope: LabelScope
) -> None:
    """agent-a's record of the hidden key folded over its earlier one and recorded the
    city that changed, one or both of the records written for a user whose erasure is
    still running. memory.record.query at a past time serves no record of that user
    (`past_time_records`), and the conflict read answers as in a world where agent-a never
    wrote the key: the shown key's conflict alone, whole, as a page of one and filtered by
    schema, by the open ones and by each key, with the same `truncated` and the same
    statements, to a reader of every row and to one who lacks a removal, whose store
    figures alone are held back. With no erasure, both are served the hidden key's
    conflict. Fails when the conflict read serves the row, whose two cities quote the
    record the erasure is deleting, and which a page of one then holds in place of the
    shown key's, as it does when the stored id is lowercased as ASCII alone, or when the
    stored id alone is folded, which turns U+A7DC into U+019B there and not in the
    name."""
    if ERASED_NEWER in ERASED_SIDES[side]:
        assert_folds_apart()
    answers: dict[str, list[Any]] = {}
    statements: dict[str, list[Any]] = {}
    for hidden in (side, ""):
        store, reader, _ = await world(f"erased-{bool(hidden)}", hidden=hidden)
        reader[0] = scope
        if hidden:
            assert (await _conflicts(50))[0] == BOTH
        store.fences = [FENCE]
        store.sent.clear()
        answers[hidden] = await _answers()
        statements[hidden] = list(store.sent)
    shown = (SHOWN, False, scope.narrows)
    assert answers[side] == answers[""] == [shown, shown, shown, ([], False, scope.narrows), shown]
    assert statements[side] == statements[""]


@pytest.mark.parametrize("scope", [PLAIN, LACKING], ids=["plain", "lacking"])
async def test_a_conflict_of_the_extractors_record_answers_as_never_written_under_a_speaker_fence(
    world: Build, scope: LabelScope
) -> None:
    """The decision extractor's record of the hidden key folded over its earlier one and
    recorded the city that changed, while an erasure of a person's words whose decisions
    reach the namespace is still running: it purges the extractor's decisions that quote
    the person, their records and conflict rows with them, and memory.record.query at a
    past time serves no record the extractor wrote (`past_time_records`). The conflict
    read answers as in a world where the extractor never wrote the key: the shown key's
    conflict alone, whole, as a page of one and filtered by schema, by the open ones and
    by each key, with the same `truncated` and the same statements, to a reader of every
    row and to one who lacks a removal, whose store figures alone are held back. With no
    erasure both are served the hidden key's conflict, and under the fence another
    writer's conflict of the key stays served, as does one of records written under the
    extractor's agent for a user or a session, which are not the extractor's. Fails when
    the conflict read leaves out the fence's users alone and serves the extractor's row,
    whose two cities quote a decision the erasure is purging, and which a page of one then
    holds in place of the shown key's, or when it leaves out every record of the
    extractor's agent."""
    answers: dict[str, list[Any]] = {}
    statements: dict[str, list[Any]] = {}
    for hidden in (EXTRACTED, ""):
        store, reader, _ = await world(f"extracted-{bool(hidden)}", hidden=hidden)
        reader[0] = scope
        if hidden:
            assert (await _conflicts(50))[0] == BOTH
        store.fences = [SPEAKER]
        store.sent.clear()
        answers[hidden] = await _answers()
        statements[hidden] = list(store.sent)
    shown = (SHOWN, False, scope.narrows)
    assert (
        answers[EXTRACTED]
        == answers[""]
        == [
            shown,
            shown,
            shown,
            ([], False, scope.narrows),
            shown,
        ]
    )
    assert statements[EXTRACTED] == statements[""]
    for other in ("earlier record", *UNDER_EXTRACTORS_AGENT):
        if other == EXTRACTED:
            continue
        store, reader, _ = await world(f"another-writer-{other}", hidden=other)
        reader[0] = scope
        store.fences = [SPEAKER]
        assert (await _conflicts(50))[0] == BOTH, other


@pytest.mark.parametrize("fence", [FENCE, SPEAKER], ids=["user erasure", "speaker erasure"])
@pytest.mark.parametrize("scope", [PLAIN, SET_READER], ids=["plain", "a shadow set"])
async def test_a_fenced_conflict_read_holds_its_figures_back_beside_a_shadow_record(
    world: Build, monkeypatch: pytest.MonkeyPatch, scope: LabelScope, fence: past_time.Fence
) -> None:
    """While the erasure ledger names a user or holds an erasure of a person's words whose
    decisions reach the namespace, the conflict statement judges the rows' records,
    reading the namespace's records under the plain filter, or under a scope that reads a
    set of the derived shadow and leaves out no row of the namespace. Once the records'
    part merges, the granule at the edge of the namespace's records holds a record of its
    shadow under a set the reader does not read, and the statement reads it with them. In
    an org that may hold a labelled row, the request beside that record answers as beside
    none, the same rows and `truncated`, and holds its store figures back, which the
    statement's rows read would tell apart. With no fence the statement reads the
    namespace's records too, for those of a `high` memory, and the request holds its
    figures back the same way. Fails when a conflict read there keeps its figures."""

    async def possible(org: str) -> bool:
        return True

    monkeypatch.setattr(label_scope, "_labels_possible", possible)
    answers: dict[bool, Any] = {}
    reads: dict[bool, int] = {}
    for shadowed in (True, False):
        store, reader, _ = await world(f"shadowed-{shadowed}", hidden="later record")
        if shadowed:
            await store.insert("loom.memory_records", [_shadow_record()])
        await store.execute("OPTIMIZE TABLE loom.memory_records FINAL")
        reader[0] = scope
        assert await _conflicts(50) == (BOTH, False, True)
        store.fences = [fence]
        store.sent.clear()
        answers[shadowed] = await _conflicts(50)
        assert len(store.sent) == 2
        reads[shadowed] = store.rows_read(*store.sent[-1])
    assert answers[True] == answers[False] == (SHOWN if fence.users else BOTH, False, True)
    assert reads[True] > reads[False]


@pytest.mark.parametrize("scope", [PLAIN, SET_READER], ids=["plain", "a shadow set"])
async def test_where_the_org_check_finds_no_labelled_row_a_fenced_conflict_read_goes_by_its_scope(
    world: Build, monkeypatch: pytest.MonkeyPatch, scope: LabelScope
) -> None:
    """In an org that holds no labelled row no derived shadow holds a row, and every reader
    of the namespace reads every record, so a fenced conflict read under the plain filter
    keeps its store figures, as a conflict read with no fence does. A scope whose
    condition reads a label column reads the records after `FINAL`, so it holds them back
    whatever the org check answers. Fails when a fenced read holds them back whatever the
    org holds, or decides them by the org check alone."""

    async def possible(org: str) -> bool:
        return False

    monkeypatch.setattr(label_scope, "_labels_possible", possible)
    store, reader, _ = await world("unlabelled", hidden="later record")
    reader[0] = scope
    store.fences = [FENCE]
    assert await _conflicts(50) == (SHOWN, False, scope.reads_labels)
    assert len(store.sent) == 2


@pytest.mark.parametrize("scope", [PLAIN, LACKING], ids=["plain", "lacking"])
async def test_the_history_of_a_record_an_erasure_fences_serves_no_version(
    world: Build, scope: LabelScope
) -> None:
    """memory.record.history serves every version of each record with no erasure. While a
    user erasure is unfinished it serves no version of a record written for that user,
    and while a speaker erasure over the namespace is unfinished none of a record the
    decision extractor wrote, as memory.history serves no version of a key the fence
    drops. The history of another writer's record is served, and so is that of a record
    written under the extractor's agent for a user or a session. The ledger is read after
    every statement of the read. Fails when the history reads no erasure ledger, and
    serves the versions an erasure is deleting, those that quote the person among them,
    or reads it before a statement, which misses an erasure that starts while that one
    runs."""
    fenced = {
        "later record": (FENCE, [True, False]),
        EXTRACTED: (SPEAKER, [False, False]),
        "extractor's agent for a user": (SPEAKER, [True, True]),
        "extractor's agent for a session": (SPEAKER, [True, True]),
    }
    for hidden, (fence, served) in fenced.items():
        store, reader, records = await world(f"history-{hidden}", hidden=hidden)
        reader[0] = scope
        assert [await _history_serves(r) for r in records] == [True, True], hidden
        store.fences = [fence]
        assert [await _history_serves(r) for r in records] == served, hidden
        assert store.fence_reads[-1] == len(store.sent), hidden


async def test_the_fence_is_read_after_the_statement_that_it_then_sends_again(
    world: Build,
) -> None:
    """The erasure ledger is read after the conflict statement, so an erasure that started
    while it ran is seen. With none, one statement is sent and the page is its own. When
    the ledger holds a user the statement did not leave out, the statement is sent again
    without that user's records and the ledger read again, and so again when a later
    reading holds the extractor's rows as well; a ledger that holds a new user at each of
    `_PAGE_READINGS_MAX` readings answers 503 with no page, and one holding an
    erasure of the namespace answers an empty page, as an erased namespace does. Fails
    when the ledger is not read, or read only before the statement, which then serves a
    record an erasure that started during it deletes."""
    store, _, _ = await world("timing", hidden="later record")
    assert (await _conflicts(50))[0] == BOTH
    assert store.fence_reads == [1] and len(store.sent) == 1
    store.sent.clear()
    store.fence_reads.clear()
    store.fences = [FENCE]
    assert (await _conflicts(50))[0] == SHOWN
    assert store.fence_reads == [1, 2] and len(store.sent) == 2
    assert [params.get("users") for _, params in store.sent] == [None, sorted(FENCE.users)]
    store.sent.clear()
    store.fence_reads.clear()
    store.fences = [FENCE, replace(FENCE, extractor=True)]
    assert (await _conflicts(50))[0] == SHOWN
    assert store.fence_reads == [1, 2, 3] and len(store.sent) == 3
    assert [params.get("fenced_agent") for _, params in store.sent] == [None, None, EXTRACTOR_AGENT]
    store.sent.clear()
    store.fence_reads.clear()
    readings = range(1, past_time._PAGE_READINGS_MAX + 1)
    store.fences = [past_time.Fence(users=frozenset(f"u{n}" for n in range(m))) for m in readings]
    with pytest.raises(BackendUnavailableError):
        await _conflicts(50)
    assert store.fence_reads == list(readings)
    store.sent.clear()
    store.fence_reads.clear()
    store.fences = [past_time.Fence(whole=True)]
    assert await _conflicts(1) == ([], False, False)
    assert store.fence_reads == [1]

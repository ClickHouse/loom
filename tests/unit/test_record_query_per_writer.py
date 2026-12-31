"""memory.record.query and the count of a namespace's records, under a label scope that
leaves out a writer's records (`record_query._build_record_query`,
`_build_record_query_at`, `record_history_start`, `active_record_tally`).

A requirement, hypothesis or experiment record is its writer's own: a write supersedes only
that writer's records of the key, so several writers' records of one key stand side by
side, and the query with no time field serves each. About a world time the query serves
the record that applied in each writer's line, as it serves them now. A record carries the
removals of its writer's memory row, so a reader who lacks one of them cannot read it, and
one written before that row took the removal is judged by that row. A hidden record
drops its writer's line alone, and a record another writer deleted serves nothing in its
own line alone: neither hides the key. Where the record history starts counts the
versions the reader may read alone. A page, its `truncated` and the count take no record
its writer's row hides, and under Postgres a read that judges the writers' rows waits for
ClickHouse to hold them first."""

from __future__ import annotations

import functools
import json
import re
from contextlib import nullcontext
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from unittest import mock

import pytest

from server.auth import reach
from server.core import ch as ch_module
from server.core import label_scope, naming, pg, request_work
from server.core.label_scope import LabelScope
from server.core.past_time import record_bound_ns, resolve_instants
from server.memory.api.models_records import (
    MemoryRecordQueryInput,
    MemoryRecordWriteInput,
    RecordFieldInput,
    RecordPredicate,
)
from server.memory.app import past_time, past_time_records
from server.memory.app import records as h
from server.memory.store import record_query, records
from server.settings import settings
from tests.unit.clickhouse_local import CLICKHOUSE, KeptCH, RecordedCH, ddl, rows_read, run, view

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


async def _write(agent: str, text: str, **valid: datetime) -> str:
    """memory.record.write of the requirement key by `agent`, with any `valid_at` or
    `valid_to` in `valid`: its record id."""
    fields = {"name": RecordFieldInput(value="x"), "text": RecordFieldInput(value=text)}
    out = await h.handle_memory_record_write(
        MemoryRecordWriteInput(
            org=ORG,
            namespace=NS,
            schema_name=SCHEMA,
            memory_key=KEY,
            agent=agent,
            fields=fields,
            **valid,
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
    """agent-a writes the key's requirement, and agent-b one the reader may read, both
    stated to start in the past, agent-b's open until a far world time; agent-b's memory
    row then takes the removal, and its next record of the key, stated to start at a later
    world time, carries it and supersedes the first, whose end it keeps. About a
    world time between that start and the first record's end, the hidden record ends
    agent-b's line for the reader who lacks the removal, who is served agent-a's record
    alone; before that start agent-b's first record applied and is served too. Fails when
    the label condition applies before each writer's line is chosen: agent-b's first
    record, which still holds then, is chosen in the hidden one's place and served. Fails
    as well when the key's record is chosen across writers first."""
    store, reader = kept
    await store.insert("loom.memory", [_writer_row("agent-a", 1), _writer_row("agent-b", 1)])
    first = await _write("agent-a", "one", valid_at=datetime(2020, 1, 1))
    second = await _write(
        "agent-b", "two", valid_at=datetime(2020, 1, 1), valid_to=datetime(2099, 1, 1)
    )
    await store.insert("loom.memory", [_writer_row("agent-b", 2, (REMOVAL,))])
    newest = await _write("agent-b", "three", valid_at=datetime(2050, 1, 1))
    between, before = datetime(2060, 1, 1), datetime(2040, 1, 1)
    assert await _served(as_of=between) == sorted([first, newest])
    reader[0] = LACKING
    assert await _served(as_of=between) == [first]
    assert await _served(as_of=before) == sorted([first, second])


async def test_a_record_written_before_its_writers_row_took_a_removal_drops_its_line_alone(
    kept: tuple[KeptCH, list[LabelScope]],
) -> None:
    """agent-a writes the key's requirement, then agent-b, and agent-b's memory row takes
    the removal after that. agent-b's record carries no removal and passes the label
    condition; the read leaves it out by its writer's row. The reader who lacks the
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


def _setup(
    records: dict[str, tuple[str, ...]],
    writers: dict[str, tuple[str, ...]] | None = None,
    *,
    named: str | None = None,
) -> list[str]:
    """The record tables holding each of `records` (agent-a's `_A`, agent-b's `_B`) with
    the removals it carries: those of its writer's memory row when it was written. With
    `writers`, `loom.memory` holds each agent's row at the key now, with its removals.
    With `named`, each record's field row `name` holds that value."""
    memory = [
        f"INSERT INTO loom.memory ({', '.join(row)}) "
        f"SELECT * FROM format(JSONEachRow, $${json.dumps(row)}$$)"
        for row in (_writer_row(agent, 1, removals) for agent, removals in (writers or {}).items())
    ]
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
        *memory,
        *(
            [
                "INSERT INTO loom.memory_record_fields (org, namespace, schema_name, record_id,"
                " field_name, field_type, value_string, version) VALUES "
                + ", ".join(
                    f"('{ORG}', '{NS}', '{SCHEMA}', '{rid}', 'name', 'string', '{named}',"
                    f" {_STAMPS[_BY[rid][1]]})"
                    for rid in records
                )
            ]
            if named is not None
            else []
        ),
    ]


class _Noted(RecordedCH):
    """A `RecordedCH` that notes, for each statement, the `log_comment` it is sent with and
    whether its work counts in the request's (`request_work.current`)."""

    def __init__(self, *setup: str) -> None:
        super().__init__(*setup)
        self.noted: list[tuple[str, str, bool]] = []

    async def query_all(self, sql: str, params: dict[str, Any] | None = None, **kw: Any) -> Any:
        comment = str(ch_module.query_settings().get("log_comment", ""))
        self.noted.append((sql, comment, request_work.current() is not None))
        return await super().query_all(sql, params, **kw)


async def _query_at(
    monkeypatch: pytest.MonkeyPatch, setup: list[str] | RecordedCH, **asked: datetime
) -> tuple[Any, list[tuple[str, dict[str, Any]]]]:
    """The reader's memory.record.query at `asked` (`as_of` or `known_as_of`), every
    statement run on clickhouse-local, over the tables `setup` builds or by `setup` itself
    when it is a client: the answer and the statements with their parameters."""
    ch = setup if isinstance(setup, RecordedCH) else RecordedCH(*setup)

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


async def test_the_history_start_leaves_out_a_record_its_writers_row_hides(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """agent-a's record, written before agent-a's memory row took the removal, so it
    carries none, then agent-b's a day later, which the reader may read. The read drops
    agent-a's record by its writer's row (`hidden_records`). A record time between the two
    finds nothing, and the answer says the time is before the retained history, with
    agent-b's write as its start under `past_time_retained_from`: what a world without
    agent-a's record answers. Fails when the start counts agent-a's versions, which pass
    the label condition: it is put before the time asked."""
    asked = datetime(2026, 1, 1, 12, tzinfo=UTC)
    hidden = {"agent-a": (REMOVAL,), "agent-b": ()}
    worlds = (_setup({_A: (), _B: ()}, hidden), _setup({_B: ()}, hidden))
    for dated in (False, True):
        monkeypatch.setattr(settings, "past_time_retained_from", dated)
        for setup in worlds:
            out, _ = await _query_at(monkeypatch, setup, known_as_of=asked)
            assert out.rows == []
            assert [g.reason for g in out.coverage.gaps] == ["before_retained_history"]
            assert out.coverage.kinds[0].retained_from == (_WRITTEN[1] if dated else None)


async def test_the_history_start_is_read_under_the_label_condition() -> None:
    """`record_history_start` answers the oldest version a reader may read: agent-a's for
    a reader of every version, agent-b's for one who lacks agent-a's removal, whether
    agent-a's memory row carries it or agent-a's record does. Only the read whose
    condition reads a label column merges versions, and only one that leaves out a removal
    reads the writers' rows."""
    for setup in (
        _setup({_A: (), _B: ()}, {"agent-a": (REMOVAL,)}),
        _setup({_A: (REMOVAL,), _B: ()}),
    ):
        ch = RecordedCH(*setup)
        assert await record_query.record_history_start(ORG, NS, PLAIN, ch=ch) == _STAMPS[0]
        assert await record_query.record_history_start(ORG, NS, LACKING, ch=ch) == _STAMPS[1]
        (plain, _, _), (lacking, _, _) = ch.answers
        assert "FINAL" not in plain and "loom.memory " not in plain
        assert "FINAL" in lacking and "loom.memory FINAL" in lacking


async def test_the_history_start_is_uncounted_in_a_request(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The history start reads past the versions of records the reader may not read, so
    inside an HTTP request its statement runs as private work (`ch.uncounted_in_request`):
    it counts in none of the request's work (`Server-Timing`), and its `log_comment` is the
    op alone, with no request id (`ch.op_named`). The content statement before it counts
    and carries the request's tag. Outside a request, where no caller is served, it runs
    as written and counts where its pass counts work. Fails when the history start runs as
    the request's own work inside a request."""
    for http in (True, False):
        noted = _Noted(*_setup({_A: (), _B: ()}, {"agent-a": (REMOVAL,)}))
        with request_work.http_owner({"type": "http"}) if http else nullcontext():
            request_work.begin()
            try:
                with ch_module.query_tag("memory.record.query req-1"):
                    asked = datetime(2026, 1, 1, 12, tzinfo=UTC)
                    await _query_at(monkeypatch, noted, known_as_of=asked)
            finally:
                request_work._current.set(None)
        content, *_, start = noted.noted
        assert "AS oldest" in start[0] and "AS oldest" not in content[0]
        assert content[1:] == ("memory.record.query req-1", True)
        if http:
            assert start[1:] == ("memory.record.query", False)
        else:
            assert start[1:] == content[1:]


# A second removal, of another namespace's label, that a writer's row can carry beside
# `REMOVAL`.
OTHER = "ops#1:default_label"


async def test_the_history_start_judges_a_writers_row_by_every_removal_it_carries() -> None:
    """agent-a's memory row carries `REMOVAL` and `OTHER`, its record neither. A reader who
    holds `REMOVAL` but lacks `OTHER` may not read agent-a's record, so the history starts
    at agent-b's; one who holds both starts it at agent-a's."""
    setup = _setup({_A: (), _B: ()}, {"agent-a": (REMOVAL, OTHER)})
    lacks_other = LabelScope(targets=(NS,), unheld={NS: (OTHER,)})
    holds_both = LabelScope(targets=(NS,), unheld={NS: ("x#9:default_label",)})
    ch = RecordedCH(*setup)
    assert await record_query.record_history_start(ORG, NS, lacks_other, ch=ch) == _STAMPS[1]
    assert await record_query.record_history_start(ORG, NS, holds_both, ch=ch) == _STAMPS[0]


async def test_the_history_start_judges_a_writers_row_while_the_removals_are_unread() -> None:
    """While the request's removal summary is unread, a row is read only when it carries
    no removal or only removals the request holds (`allowed`). agent-a's memory row
    carries `REMOVAL`, its record none: a request that holds `REMOVAL`'s holder starts the
    history at agent-a's record, one that holds another's at agent-b's. Fails when the
    writer rows' term is left out under the unread form."""
    ch = RecordedCH(*_setup({_A: (), _B: ()}, {"agent-a": (REMOVAL,)}))
    holds = LabelScope(targets=(NS,), summary_unread=True, allowed=frozenset({"hr#3"}))
    other = LabelScope(targets=(NS,), summary_unread=True, allowed=frozenset({"ops#1"}))
    assert await record_query.record_history_start(ORG, NS, holds, ch=ch) == _STAMPS[0]
    assert await record_query.record_history_start(ORG, NS, other, ch=ch) == _STAMPS[1]
    assert "arrayAll" in ch.answers[-1][0] and "loom.memory FINAL" in ch.answers[-1][0]


async def test_the_history_start_reads_the_writers_rows_of_its_namespace_alone() -> None:
    """The writers' memory rows are read in the namespace itself, never in a shadow of it the
    scope reads, one read on the reader's own rows alone included: a writer's row at a
    record's key is in the record's namespace. So a reader of one namespace never reads the
    org's other memory rows, or the shadow's, under `FINAL`, and each set goes to the primary
    index only up to `_WRITER_INDEX_MAX_KEYS` elements. Fails when the read filters
    `loom.memory` by the org and the writers' set alone, binds a shadow, or keeps every set
    from the index."""
    shadow = naming.shadow_of(NS)
    reads_shadow = replace(
        LACKING, shadows={shadow: (7,)}, own_only={shadow: frozenset({8})}, own_actor="agent-b"
    )
    for scope in (LACKING, reads_shadow):
        ch = RecordedCH(*_setup({_A: (), _B: ()}, {"agent-a": (REMOVAL,)}))
        assert await record_query.record_history_start(ORG, NS, scope, ch=ch) == _STAMPS[1]
        sql, params, _ = ch.answers[-1]
        writers_read = sql.split("FROM loom.memory FINAL", 1)[1].split(" AND (", 1)[0]
        bound = re.findall(r"\bnamespace IN \{(\w+):Array\(String\)\}", writers_read)
        assert [params[name] for name in bound] == [[NS]]
        assert sql.endswith(
            "use_index_for_in_with_subqueries_max_values = 1000, "
            "ignore_data_skipping_indices = 'memory_key_bloom,memory_key_ngram'"
        )


async def test_the_history_start_judges_the_writers_rows_as_the_barrier_does() -> None:
    """The statement reads the writers' rows exactly when `judges_writers`, the test the
    Postgres barrier before it takes, answers yes, so the two cannot disagree: not for a
    scope that leaves out nothing or only a removal of another namespace, and for one that
    leaves out a removal of the namespace or reads the removals unread."""
    scopes = (
        PLAIN,
        LACKING,
        LabelScope(targets=(NS,), summary_unread=True, allowed=frozenset({"hr#3"})),
        LabelScope(targets=(NS,), unheld={"elsewhere": (REMOVAL,)}),
    )
    ch = RecordedCH(*_setup({_A: (), _B: ()}, {"agent-a": (REMOVAL,)}))
    for scope in scopes:
        await record_query.record_history_start(ORG, NS, scope, ch=ch)
    judged = [record_query.judges_writers(scope, NS) for scope in scopes]
    assert judged == [False, True, True, False]
    assert ["loom.memory FINAL" in sql for sql, _, _ in ch.answers] == judged


# memory.record.query's paths, each asked after both records were written: now, for an
# audience that narrows the read, at a record time and about a world time.
_AFTER = datetime(2026, 1, 5, tzinfo=UTC)
_PATHS: dict[str, dict[str, datetime]] = {
    "now": {},
    "for an audience": {},
    "at a record time": {"known_as_of": _AFTER},
    "about a world time": {"as_of": _AFTER},
}


def _reading(monkeypatch: pytest.MonkeyPatch, ch: Any, scope: LabelScope) -> None:
    """Every read of the request on `ch`, under `scope`, with no erasure running."""

    async def load(org: str, targets: tuple[str, ...] | None) -> LabelScope:
        return replace(scope, targets=targets)

    async def no_erasure(*_: Any) -> past_time.Fence:
        return past_time.Fence()

    monkeypatch.setattr(label_scope, "_loader", load)
    monkeypatch.setattr(past_time, "_fence", no_erasure)
    for module in (h, past_time_records):
        monkeypatch.setattr(module, "get_client", lambda: ch)
    monkeypatch.setattr("server.core.ch.get_client", lambda: ch)


async def _page(path: str, limit: int = 1, **asked: Any) -> tuple[list[str], bool]:
    """The ids memory.record.query serves of the requirement schema along `path`, `limit`
    a page, with any `filters` and `predicates` in `asked`, and whether it says records
    are left past the page (`truncated`)."""
    query = MemoryRecordQueryInput(
        org=ORG, namespace=NS, schema_name=SCHEMA, limit=limit, **_PATHS[path], **asked
    )
    with mock.patch.object(reach, "narrowed", lambda: path == "for an audience"):
        out = await h.handle_memory_record_query(query)
    return [r.record_id for r in out.rows], out.truncated


@pytest.mark.parametrize("path", sorted(_PATHS))
async def test_a_page_counts_no_record_its_writers_row_hides(
    monkeypatch: pytest.MonkeyPatch, path: str
) -> None:
    """agent-a's record, then agent-b's a day later, neither carrying a removal; agent-b's
    memory row carries the one the reader lacks, so the read drops agent-b's record. A page
    of one record serves agent-a's and says no record is left past it: what a world
    without agent-b's record answers. A page of two answers the same. A reader of every
    row is served agent-b's on a page of one, which says a record is left. Fails when the
    page statement judges a record by its own label alone: agent-b's, the newest, takes
    the page's one place and is dropped after, so the page serves nothing and says a
    record is left past it, which tells the reader a record it may not read exists."""
    monkeypatch.setattr(pg, "enabled", lambda: False)
    writers = {"agent-a": (), "agent-b": (REMOVAL,)}
    seen = {}
    for world, records_held in {"beside": {_A: (), _B: ()}, "without": {_A: ()}}.items():
        _reading(monkeypatch, RecordedCH(*_setup(records_held, writers)), LACKING)
        seen[world] = (await _page(path), await _page(path, limit=2))
    assert seen["beside"] == seen["without"] == (([_A], False), ([_A], False))
    _reading(monkeypatch, RecordedCH(*_setup({_A: (), _B: ()}, writers)), PLAIN)
    assert await _page(path) == ([_B], True)


# A filter and a predicate a record whose field row `name` holds "x" passes.
_PASSED: dict[str, Any] = {
    "filters": {"name": "x"},
    "predicates": [RecordPredicate(field="name", op="ne", string="y")],
}
# Where each path's page statement tests the field rows: joined, grouped and tested in
# `HAVING` (`_matching_records`), or in a pass over them (`_FIELDS_PASS`).
_FIELD_FORM = {
    "now": "LEFT JOIN loom.memory_record_fields AS f FINAL",
    "for an audience": "LEFT JOIN loom.memory_record_fields AS f FINAL",
    "at a record time": "SELECT f.record_id FROM loom.memory_record_fields AS f FINAL",
    "about a world time": "SELECT f.record_id FROM loom.memory_record_fields AS f FINAL",
}


@pytest.mark.parametrize("path", sorted(_PATHS))
async def test_a_filtered_page_counts_no_record_its_writers_row_hides(
    monkeypatch: pytest.MonkeyPatch, path: str
) -> None:
    """The page of `test_a_page_counts_no_record_its_writers_row_hides` asked with a filter
    and a predicate both records pass, on clickhouse-local. Now and for an audience the
    page statement takes the writer term beside its join of the field rows, grouped, with
    the predicates in `HAVING`; at a past time beside the pass over the field rows, where
    the source's alias `r` is bound again in the term's subqueries. Each answers as the
    page without a predicate does, and a filter neither record passes answers an empty
    page that says no record is left. Fails when the term does not run in either form, or
    reads the outer `r` in its subqueries: agent-b's record then takes the page's place."""
    monkeypatch.setattr(pg, "enabled", lambda: False)
    writers = {"agent-a": (), "agent-b": (REMOVAL,)}
    seen, pages = {}, []
    for world, records_held in {"beside": {_A: (), _B: ()}, "without": {_A: ()}}.items():
        ch = RecordedCH(*_setup(records_held, writers, named="x"))
        _reading(monkeypatch, ch, LACKING)
        seen[world] = (await _page(path, **_PASSED), await _page(path, limit=2, **_PASSED))
        pages += [sql for sql, _, _ in ch.answers if _FIELD_FORM[path] in sql]
    assert seen["beside"] == seen["without"] == (([_A], False), ([_A], False))
    assert len(pages) == 4 and all("loom.memory FINAL" in sql for sql in pages)
    assert await _page(path, filters={"name": "y"}) == ([], False)
    _reading(monkeypatch, RecordedCH(*_setup({_A: (), _B: ()}, writers, named="x")), PLAIN)
    assert await _page(path, **_PASSED) == ([_B], True)


# Another schema's records beside the requirement's, each by a writer of its own, and
# memory rows of other writers, all of the namespace.
_OTHER_RECORDS, _OTHER_ROWS = 2_000, 20_000
_BESIDE = [
    f"INSERT INTO loom.memory_records ({_RECORDS}) SELECT generateUUIDv4(number), '{ORG}',"
    f" '{NS}', toUUID('22222222-2222-2222-2222-222222222222'), 'vendor',"
    " concat('v:', toString(number)), concat('w-', toString(number)), '-', '-', '{}',"
    f" 'active', '2026-01-01 00:00:00', '2026-01-01 00:00:00', 1, [] FROM numbers({_OTHER_RECORDS})",
    "INSERT INTO loom.memory (org, namespace, agent, user_id, session_id, memory_key,"
    f" memory_type, value, version, reach_removed) SELECT '{ORG}', '{NS}',"
    f" concat('w-', toString(number)), '-', '-', concat('v:', toString(number)), 'vendor',"
    f" 'x', 1, [] FROM numbers({_OTHER_ROWS})",
    "OPTIMIZE TABLE loom.memory_records FINAL",
    "OPTIMIZE TABLE loom.memory FINAL",
]


async def test_a_page_judges_the_writers_of_its_schemas_records_alone(tmp_path: Path) -> None:
    """The page statement judges only its schema's records by their writers' rows
    (`writers_hidden_and` with `of_schema`): beside another schema's 2,000 records and
    20,000 memory rows of the namespace, it serves the same page, and the rows it reads
    grow by less than the namespace's memory rows, since its set of writers holds the two
    of its own records and the primary index prunes the read of `loom.memory` by it. Fails
    when the term judges every record of the namespace: the set then holds 2,002 writers,
    past `_WRITER_INDEX_MAX_KEYS`, and the read takes every memory row of the namespace."""
    asked = MemoryRecordQueryInput(org=ORG, namespace=NS, schema_name=SCHEMA, limit=1)
    sql, params = record_query._build_record_query(asked, LACKING)
    writers = {"agent-a": (), "agent-b": (REMOVAL,)}
    answers, read = {}, {}
    for world, beside in {"alone": [], "beside": _BESIDE}.items():
        answers[world], read[world] = rows_read(
            sql,
            params,
            path=tmp_path / world,
            setup=[*_setup({_A: (), _B: ()}, writers), *beside],
        )
    assert answers["alone"] == answers["beside"] == [{"record_id": _A, "memory_key": KEY}]
    assert read["beside"] - read["alone"] < _OTHER_ROWS, read


# A clickhouse-local configuration that keeps a query log.
_QUERY_LOG = (
    "<clickhouse><query_log><database>system</database><table>query_log</table></query_log>"
    "</clickhouse>"
)
# The test of the writers' keys alone in the writer term, and its setting that leaves the
# key indexes unread.
_KEYS_ALONE = re.compile(r"\n +AND memory_key IN \(\n +SELECT w\.memory_key [^\n]*\)")
_INDEXES_UNREAD = ", ignore_data_skipping_indices = 'memory_key_bloom,memory_key_ngram'"
# A schema with a record at each of 1,001 keys, a set of writers' rows past
# `_WRITER_INDEX_MAX_KEYS`, and one with 100, within it.
_SCHEMAS = {"wide": ("a-0", 1_001), "narrow": ("a-1", 100)}


def _schema_rows(schema: str, agent: str, count: int) -> list[str]:
    """`count` records of `schema` by `agent`, one a key, and its memory row at each key,
    one in a hundred carrying the removal."""
    return [
        f"INSERT INTO loom.memory_records ({_RECORDS}) SELECT generateUUIDv4(number), '{ORG}',"
        f" '{NS}', toUUID('11111111-1111-1111-1111-111111111111'), '{schema}',"
        f" concat('{schema}:', toString(number)), '{agent}', '-', '-', '{{}}', 'active',"
        f" '2026-01-01 00:00:00', '2026-01-01 00:00:00', 1, [] FROM numbers({count})",
        "INSERT INTO loom.memory (org, namespace, agent, user_id, session_id, memory_key,"
        f" memory_type, value, version, reach_removed) SELECT '{ORG}', '{NS}', '{agent}', '-',"
        f" '-', concat('{schema}:', toString(number)), '{schema}', 'x', 1,"
        f" if(number % 100 = 0, ['{REMOVAL}'], []) FROM numbers({count})",
    ]


async def test_the_writer_term_reads_by_the_writers_keys_and_leaves_the_key_indexes_unread(
    tmp_path: Path,
) -> None:
    """Beside 20,000 memory rows of other writers, a page judges its schema's writers'
    rows (`writers_hidden_and`) in fewer bytes than the same statement without the test
    of their keys alone, past `_WRITER_INDEX_MAX_KEYS`, where the primary index takes no
    set and that test lets ClickHouse read the other columns only where a key matches;
    and within the cap in fewer compressed bytes than the same statement that reads the
    key indexes, whose files cover the namespace's range while the primary index already
    prunes the read to the writers' rows. Each pair serves the same page. Fails when the
    term drops that test, or the statement that setting: the pair is then one statement
    and reads the same bytes."""
    config, db = tmp_path / "query_log.xml", tmp_path / "db"
    config.write_text(_QUERY_LOG)
    others = (
        "INSERT INTO loom.memory (org, namespace, agent, user_id, session_id, memory_key,"
        f" memory_type, value, version, reach_removed) SELECT '{ORG}', '{NS}',"
        " concat('b-', toString(number % 50)), '-', concat('s-', toString(number % 7)),"
        f" concat('note:', toString(number)), 'note', 'x', 1, [] FROM numbers({_OTHER_ROWS})"
    )
    setup = [ddl("memory"), ddl("memory_records"), others]
    setup += [row for schema, writer in _SCHEMAS.items() for row in _schema_rows(schema, *writer)]
    setup += ["OPTIMIZE TABLE loom.memory FINAL", "OPTIMIZE TABLE loom.memory_records FINAL"]
    run(setup, "SELECT 1", path=db, config=config)
    pages = {}
    for schema in _SCHEMAS:
        asked = MemoryRecordQueryInput(org=ORG, namespace=NS, schema_name=schema, limit=1)
        sql, params = record_query._build_record_query(asked, LACKING)
        forms = {"shipped": sql, "keys": _KEYS_ALONE.sub("", sql)}
        forms["indexes"] = sql.replace(_INDEXES_UNREAD, "")
        for form, text in forms.items():
            logged = {"log_queries": 1, "log_comment": f"{schema} {form}"}
            pages[schema, form] = run([], text, params, path=db, config=config, settings=logged)
    logged_reads = run(
        ["SYSTEM FLUSH LOGS"],
        "SELECT log_comment, read_bytes, ProfileEvents['ReadCompressedBytes'] AS compressed"
        " FROM system.query_log WHERE type = 'QueryFinish' AND query_kind = 'Select'"
        " AND log_comment != ''",
        path=db,
        config=config,
    )
    read = {
        tuple(row["log_comment"].split()): (int(row["read_bytes"]), int(row["compressed"]))
        for row in logged_reads
    }
    assert len(read) == len(logged_reads) == 6, logged_reads
    for schema in _SCHEMAS:
        assert pages[schema, "shipped"] == pages[schema, "keys"] == pages[schema, "indexes"]
        # The page's record and the one past it, which says the page is truncated.
        assert len(pages[schema, "shipped"]) == 2
    assert read["wide", "shipped"][0] < read["wide", "keys"][0], read
    assert read["narrow", "shipped"][1] < read["narrow", "indexes"][1], read


async def test_the_records_count_leaves_out_a_record_its_writers_row_hides(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The count of the namespace's active records (`records.record_tally`, which
    `namespace.inventory`, a public grant's counts and a label change's counts read) over
    agent-a's record and agent-b's, whose writer's memory row carries the removal the
    reader lacks: one record and agent-a's write, what a world without agent-b's record
    answers. A reader of every row counts both, with agent-b's write the newest. Fails
    when the count judges each record by its own label alone: it counts agent-b's record
    and its write."""
    monkeypatch.setattr(pg, "enabled", lambda: False)
    writers = {"agent-a": (), "agent-b": (REMOVAL,)}
    seen = {}
    for world, records_held in {"beside": {_A: (), _B: ()}, "without": {_A: ()}}.items():
        _reading(monkeypatch, RecordedCH(*_setup(records_held, writers)), LACKING)
        seen[world] = await h.record_tally(ORG, NS)
    assert seen["beside"] == seen["without"]
    assert seen["beside"][0] == 1
    _reading(monkeypatch, RecordedCH(*_setup({_A: (), _B: ()}, writers)), PLAIN)
    count, newest = await h.record_tally(ORG, NS)
    assert count == 2 and newest != seen["beside"][1]


# The reads of `_PATHS` and the records count, each read under Postgres after the barrier.
_JUDGED_READS = {
    **{f"memory.record.query {path}": functools.partial(_page, path) for path in _PATHS},
    "records.record_tally": functools.partial(h.record_tally, ORG, NS),
}


@pytest.mark.parametrize("read", sorted(_JUDGED_READS))
async def test_under_postgres_a_read_that_judges_writers_waits_for_their_rows_first(
    monkeypatch: pytest.MonkeyPatch, read: str
) -> None:
    """Under the Postgres authority ClickHouse's copy of a writer's memory row trails its
    commit, so a reader who lacks a removal waits at the namespace's delivery barrier for
    memory rows once, before memory.record.query's page statement on each path (the
    history start at a past time reads after it) and before the records count; a barrier
    that refuses (past the wait, or under a parked delivery) answers 503
    PROJECTION_BEHIND with no statement sent. A reader who lacks none waits at no barrier.
    Fails when a statement is sent without the wait: a writer's row whose removal is not
    published yet leaves its record on the page, in `truncated` or in the count."""
    from server.memory.app.pg_admission import ProjectionBehindError
    from server.memory.app.search import pg_validation
    from server.memory.store import pg_records

    events: list[str] = []

    class _Logged(RecordedCH):
        async def query_all(self, sql: str, params: dict[str, Any] | None = None, **kw: Any) -> Any:
            events.append("statement")
            return await super().query_all(sql, params, **kw)

    behind = False

    async def admit(org: str, namespaces: list[str], **_: Any) -> bool:
        events.append(f"barrier {org} {namespaces}")
        if behind:
            raise ProjectionBehindError("a memory row is not in ClickHouse yet")
        return False

    async def no_heads(*_: Any) -> tuple[list[dict[str, Any]], dict[str, Any]]:
        return [], {}

    async def none_hidden(*_: Any) -> set[str]:
        return set()

    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(pg_validation, "admit_review_rows", admit)
    monkeypatch.setattr(pg_records, "heads_by_ids", no_heads)
    monkeypatch.setattr(pg_records, "hidden_heads", none_hidden)
    monkeypatch.setattr(settings, "past_time_retained_from", True)
    ch = _Logged(*_setup({_A: (), _B: ()}, {"agent-a": (), "agent-b": (REMOVAL,)}))
    _reading(monkeypatch, ch, LACKING)
    await _JUDGED_READS[read]()
    assert events[:2] == [f"barrier {ORG} {[NS]}", "statement"]
    assert events.count(f"barrier {ORG} {[NS]}") == 1
    events.clear()
    _reading(monkeypatch, ch, PLAIN)
    await _JUDGED_READS[read]()
    assert events and set(events) == {"statement"}
    events.clear()
    behind = True
    _reading(monkeypatch, ch, LACKING)
    with pytest.raises(ProjectionBehindError):
        await _JUDGED_READS[read]()
    assert events == [f"barrier {ORG} {[NS]}"]

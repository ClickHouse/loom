"""The reads of typed records named below serve no record of a memory whose row is `high`
in any version.

A record written for a memory (its key, with its writer's agent, user and session) is
judged by every version of that writer's memory row at the key, under the namespace or its
derived shadow: live or deleted, earlier or later, under any memory id. Where one of them
is `high`, memory.record.query (with no time field, at a past time and for an audience),
memory.record.history, memory.record.conflicts and the search records leg leave the record
out in their statement, before any `LIMIT`, whatever its status and whatever the request's
label scope reads. So a page beside such a record is a full page, and the page, its
`truncated`, where the record history starts and the statements sent are those of a
namespace that never held the record. Each of those reads and a keyed record write hold
the request's store figures back, whatever the org holds. A record write by another
writer reads the key as holding no record: its reply and its refusal of a version are a
first write's. The record's own writer's write answers the `fold` and the field count of
a first write, names the record it superseded and stores no conflict row. A record with
no key, or whose writer has no row at the key, has no row to be `high`. The statements run
on clickhouse-local over the real table definitions."""

from __future__ import annotations

import json
import re
from collections.abc import Awaitable, Callable
from dataclasses import replace
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any
from uuid import UUID

import pytest

from server.core import ch_params, label_scope, pg, request_work
from server.core.errors import PreconditionFailedError
from server.core.label_scope import LabelScope
from server.core.naming import shadow_of
from server.core.past_time import bound_time, record_bound_ns
from server.memory.api.models_records import (
    MemoryRecordConflictsInput,
    MemoryRecordHistoryInput,
    MemoryRecordQueryInput,
    MemoryRecordWriteInput,
    RecordFieldInput,
)
from server.memory.app import past_time, past_time_records
from server.memory.app import records as h
from server.memory.app.retrieval.label import labelled
from server.memory.app.retrieval.side_legs import _search_memory_records
from server.memory.domain import record_writers
from server.memory.domain.record_kinds import KINDS, STATED_FIELDS
from server.memory.domain.search_types import SearchQuery
from server.memory.store import pg_records, reads, record_query
from server.memory.store.records import _active
from server.settings import settings
from tests.unit.clickhouse_local import CLICKHOUSE, KeptCH, ddl, run, view

# The cases that run their statements need the `clickhouse` binary.
_local = pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")

ORG, NS, SCHEMA = "o", "n", "vendor"
# When each stored row was written.
WRITTEN = datetime(2026, 12, 14, 9, 30, 0)
# A removal a reader may not hold, and that reader's label scope.
_REMOVAL = "hr#3:default_label"
_LACKING = LabelScope(targets=(NS,), unheld={NS: (_REMOVAL,)})
# The keys the records are written at: the first holds a `high` row of agent-a.
HIGH_KEY, PLAIN_KEY, ROWLESS_KEY = "vendor:high", "vendor:plain", "vendor:rowless"
# A world time after every write.
LATER = datetime(2100, 1, 1)
# A record time after every write: each row's version stamp is a small number.
KNOWN = datetime(2026, 12, 20)


def _rid(n: int) -> str:
    return f"{n:08d}-1111-4111-8111-111111111111"


def _memory(
    key: str,
    version: int,
    sensitivity: str = "",
    *,
    agent: str = "agent-a",
    deleted: bool = False,
    life: int = 1,
    namespace: str = NS,
) -> dict[str, Any]:
    """A version of `agent`'s memory row at `key` under `namespace`, labelled
    `sensitivity`, of the key's `life`: a key deleted and written again takes a new memory
    id."""
    return {
        "org": ORG,
        "namespace": namespace,
        "agent": agent,
        "user_id": "-",
        "session_id": "-",
        "memory_key": key,
        "memory_id": str(UUID(int=life)),
        "value": '"a fact"',
        "version": version,
        "sensitivity": sensitivity,
        "tombstoned_at": WRITTEN if deleted else None,
    }


def _record(
    n: int,
    key: str,
    *,
    status: str = "active",
    agent: str = "agent-a",
    rating: str = "4",
    valid_at: datetime | None = None,
) -> dict[str, Any]:
    """Record `n` of the vendor schema at `key`, written by `agent` and rated `rating`:
    its row in `loom.memory_records`, updated `n` seconds after WRITTEN."""
    return {
        "record_id": _rid(n),
        "org": ORG,
        "namespace": NS,
        "schema_id": str(UUID(int=7)),
        "schema_name": SCHEMA,
        "memory_key": key,
        "identity_agent": agent,
        "user_id": "-",
        "session_id": "-",
        "record_json": json.dumps({"name": key, "rating": rating}),
        "status": status,
        "valid_at": valid_at,
        "version": n,
        "created_at": WRITTEN,
        "updated_at": WRITTEN + timedelta(seconds=n),
        "tombstoned_at": WRITTEN if status == "tombstoned" else None,
    }


def _rating_row(n: int, rating: str) -> dict[str, Any]:
    """The typed `rating` field row of record `n`."""
    return {
        "org": ORG,
        "namespace": NS,
        "schema_name": SCHEMA,
        "record_id": _rid(n),
        "field_name": "rating",
        "field_type": "string",
        "value_string": rating,
        "value_state": "value",
        "version": n,
        "created_at": WRITTEN,
    }


def _conflict(n: int, key: str, prior: int, incoming: int) -> dict[str, Any]:
    """A `rating` disagreement at `key` between records `prior` and `incoming`, detected
    `n` seconds after WRITTEN."""
    return {
        "org": ORG,
        "namespace": NS,
        "schema_name": SCHEMA,
        "memory_key": key,
        "field_name": "rating",
        "prior_value": '"4"',
        "incoming_value": '"5"',
        "prior_record_id": _rid(prior),
        "incoming_record_id": _rid(incoming),
        "detected_at": WRITTEN + timedelta(seconds=n),
        "version": n,
    }


class _Sent(KeptCH):
    """A kept store that records the text of each read it is sent."""

    def __init__(self, path: Path, *setup: str) -> None:
        super().__init__(path, *setup)
        self.sent: list[str] = []

    async def query_all(self, sql: str, params: dict[str, Any] | None = None, **kw: Any) -> Any:
        self.sent.append(sql)
        return await super().query_all(sql, params, **kw)


_TABLES = (
    ddl("memory"),
    ddl("memory_versions"),
    view("memory_versions_mv"),
    ddl("memory_records"),
    ddl("memory_record_versions"),
    view("memory_record_versions_mv"),
    ddl("memory_record_fields"),
    ddl("memory_record_conflicts"),
)
Stored = tuple[_Sent, list[LabelScope]]


@pytest.fixture
def stored(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Stored:
    """`loom.memory`, the history of its versions and the record tables on clickhouse-local
    under the ClickHouse authority, a vendor schema of an identity `name` and a `rating`,
    and the label scope every read takes, `reader[0]`: the plain filter until a test
    narrows it. The org's label check answers that it holds no labelled row, and no erasure
    runs."""
    kept = _Sent(tmp_path, *_TABLES)
    reader = [LabelScope(targets=(NS,))]

    async def load(org: str, targets: tuple[str, ...] | None) -> LabelScope:
        return replace(reader[0], targets=targets)

    async def schema_by_name(org: str, ns: str, name: str) -> dict[str, Any]:
        return {"schema_id": str(UUID(int=7)), "status": "active"}

    async def schema_fields(org: str, ns: str, schema: Any) -> list[dict[str, Any]]:
        field = {"field_type": "string", "required": False, "enum_values": []}
        return [
            {**field, "field_name": "name", "identity": True},
            {**field, "field_name": "rating", "identity": False},
        ]

    async def no_erasure(*_: Any) -> past_time.Fence:
        return past_time.Fence()

    async def no_labelled_row(org: str) -> bool:
        return False

    monkeypatch.setattr(pg, "enabled", lambda: False)
    monkeypatch.setattr(label_scope, "_loader", load)
    monkeypatch.setattr(label_scope, "_labels_possible", no_labelled_row)
    monkeypatch.setattr(h, "_schema_by_name", schema_by_name)
    monkeypatch.setattr(h, "_schema_fields", schema_fields)
    monkeypatch.setattr(past_time, "_fence", no_erasure)
    # Each module that names the client, and the one the stores take by default.
    for module in (h, past_time_records):
        monkeypatch.setattr(module, "get_client", lambda: kept)
    monkeypatch.setattr("server.core.ch.get_client", lambda: kept)
    return kept, reader


async def _query(**asked: Any) -> Any:
    """memory.record.query of the vendor schema."""
    query = MemoryRecordQueryInput(org=ORG, namespace=NS, schema_name=SCHEMA, **asked)
    return await h.handle_memory_record_query(query)


async def _page(**asked: Any) -> tuple[list[str], bool]:
    """The ids memory.record.query serves of the vendor schema, newest first, and whether
    it says more matched."""
    out = await _query(**asked)
    return [r.record_id for r in out.rows], out.truncated


async def _served(**asked: Any) -> list[str]:
    """The ids memory.record.query serves of the vendor schema, newest first."""
    return (await _page(**asked))[0]


async def _history(*records: int) -> list[tuple[str, str]]:
    """The versions memory.record.history serves of each of `records`: (id, status) each,
    sorted."""
    served = []
    for n in records:
        asked = MemoryRecordHistoryInput(org=ORG, namespace=NS, record_id=_rid(n))
        served += [
            (r.record_id, r.status) for r in (await h.handle_memory_record_history(asked)).rows
        ]
    return sorted(served)


async def _conflicts(**asked: Any) -> tuple[list[str], bool]:
    """The keys of the conflicts memory.record.conflicts serves, newest detection first,
    and whether it says more matched."""
    out = await h.handle_memory_record_conflicts(
        MemoryRecordConflictsInput(org=ORG, namespace=NS, **asked)
    )
    return [r.memory_key for r in out.rows], out.truncated


def _search(words: str = "vendor rating", agent: str = "*", **bounds: Any) -> SearchQuery:
    """A private search of `agent`'s rows, every agent's by default, for `words`, within
    the user and session `bounds`."""
    return SearchQuery(
        org=ORG,
        namespace=NS,
        scope="private",
        agent=agent,
        embedding_model="m",
        query_vec=[],
        top_k=10,
        query_text=words,
        **bounds,
    )


async def _leg_hits(kept: KeptCH, words: str = "vendor rating", **cut: Any) -> list[str]:
    """The record ids the search records leg returns for `words`, best first."""
    hits = await _search_memory_records(kept, await labelled(_search(words)), **cut)
    return [hit.source_resource_id for hit in hits]


async def _four_records(kept: KeptCH) -> None:
    """Agent-a's rows at the `high` and the plain key, and four records, newest update
    last: one at the plain key, one with no key, one at a key its writer has no row at,
    and one at the `high` key."""
    await kept.insert(
        "loom.memory", [_memory(HIGH_KEY, 1, "high"), _memory(PLAIN_KEY, 1, "medium")]
    )
    records = [
        _record(1, PLAIN_KEY),
        _record(2, ""),
        _record(3, ROWLESS_KEY),
        _record(4, HIGH_KEY, rating="9"),
    ]
    await kept.insert("loom.memory_records", records)


@_local
@pytest.mark.parametrize("narrowed", [False, True], ids=["plain scope", "narrowing scope"])
async def test_a_query_serves_no_record_of_a_high_memory(stored: Stored, narrowed: bool) -> None:
    """memory.record.query over four records, under a scope that leaves out no row of the
    namespace and under one that leaves out a removal none of the rows carries. The record
    at the key whose writer's row is `high` is in no page, whatever the limit, and a filter
    only its value passes answers nothing. The record of a row that is not `high`, the
    record with no key and the record whose writer has no row at the key are served. The
    record is left out before the page is cut: it takes no place in a page of one, and a
    predicate it passes beside one served record answers that record with nothing cut.
    Fails when the record is served under either scope, or when it takes a place in a
    page or counts in `truncated`."""
    kept, reader = stored
    await _four_records(kept)
    await kept.insert("loom.memory_record_fields", [_rating_row(4, "9"), _rating_row(1, "4")])
    if narrowed:
        reader[0] = _LACKING
    out = await _query()
    assert [r.record_id for r in out.rows] == [_rid(3), _rid(2), _rid(1)]
    assert out.coverage is not None and out.coverage.legs[0].hits == 3
    # The newest record is the one left out: each page holds the newest served records.
    assert await _page(limit=1) == ([_rid(3)], True)
    assert await _page(limit=2) == ([_rid(3), _rid(2)], True)
    assert await _page(limit=3) == ([_rid(3), _rid(2), _rid(1)], False)
    # Two records pass the predicate, the one left out and one served: nothing is cut.
    passed = [{"field": "rating", "op": "gte", "string": "4"}]
    assert await _page(predicates=passed, limit=1) == ([_rid(1)], False)
    assert await _page(filters={"rating": "9"}) == ([], False)
    assert await _served(filters={"rating": "4"}) == [_rid(1)]


@_local
async def test_a_query_at_a_past_time_serves_no_record_of_a_high_memory(stored: Stored) -> None:
    """memory.record.query about a world time at which the `high` key's record is one a
    later record superseded, about a later one at which it is the key's active record, and
    at a record time after every write. None serves a record of the `high` key, and the
    plain key's record is served, in a page of one too, with nothing cut. Fails when a
    read at a past time serves either record of the `high` key, or counts one in the page
    or in `truncated`."""
    kept, _ = stored
    await kept.insert("loom.memory", [_memory(HIGH_KEY, 1, "high"), _memory(PLAIN_KEY, 1)])
    early, late = datetime(2026, 1, 1), datetime(2090, 1, 1)
    records = [
        _record(1, PLAIN_KEY, valid_at=early),
        _record(2, HIGH_KEY, status="superseded", valid_at=early),
        _record(3, HIGH_KEY, valid_at=late),
    ]
    await kept.insert("loom.memory_records", records)
    for asked in ({"as_of": datetime(2080, 1, 1)}, {"as_of": LATER}, {"known_as_of": KNOWN}):
        assert await _page(**asked) == ([_rid(1)], False)
        assert await _page(limit=1, **asked) == ([_rid(1)], False)


@_local
@pytest.mark.parametrize("dated", [False, True], ids=["start not dated", "start dated"])
async def test_the_record_history_starts_at_the_oldest_record_a_record_read_serves(
    stored: Stored, monkeypatch: pytest.MonkeyPatch, dated: bool
) -> None:
    """A record at the plain key, and memory.record.query at a record time before it;
    then an older record at the `high` key, written before the time asked, and the same
    query. Both answers serve nothing and say the time asked is before the record
    history, which starts at the plain key's record where `past_time_retained_from`
    dates it, and both send the same statements. Fails when where the record history
    starts counts a version of a record the query leaves out."""
    kept, _ = stored
    monkeypatch.setattr(settings, "past_time_retained_from", dated)
    # The version stamps of the two records: the `high` key's is a minute older.
    older, shown = (record_bound_ns(WRITTEN + timedelta(seconds=s)) for s in (1, 60))
    asked = bound_time(shown) - timedelta(microseconds=1)
    await kept.insert("loom.memory", [_memory(PLAIN_KEY, 1)])
    await kept.insert("loom.memory_records", [_record(1, PLAIN_KEY) | {"version": shown}])
    answers: list[Any] = []
    sent: list[list[str]] = []
    for beside in (False, True):
        if beside:
            await kept.insert("loom.memory", [_memory(HIGH_KEY, 1, "high"), _memory(HIGH_KEY, 2)])
            await kept.insert("loom.memory_records", [_record(2, HIGH_KEY) | {"version": older}])
        kept.sent.clear()
        out = await _query(known_as_of=asked)
        assert out.coverage is not None and out.coverage.kinds
        reasons = sorted(str(g.reason) for g in out.coverage.gaps)
        answers.append((out.rows, out.truncated, reasons, out.coverage.kinds[0].retained_from))
        sent.append(list(kept.sent))
    start = bound_time(shown) if dated else None
    assert answers[0] == answers[1] == ([], False, ["before_retained_history"], start)
    assert sent[0] == sent[1] and any("min(version) AS oldest" in sql for sql in sent[0])


@_local
async def test_a_history_serves_no_version_of_a_record_of_a_high_memory(stored: Stored) -> None:
    """memory.record.history of the `high` key's active record, of the record it
    superseded and of the plain key's record. No version of either record of the `high`
    key is served, and the plain record's is. Fails when a version of a record whose
    writer's row is `high` is served, the superseded record's included: it holds the same
    fields the active one does."""
    kept, _ = stored
    await kept.insert("loom.memory", [_memory(HIGH_KEY, 1, "high"), _memory(PLAIN_KEY, 1)])
    records = [
        _record(1, PLAIN_KEY),
        _record(2, HIGH_KEY, status="superseded"),
        _record(3, HIGH_KEY),
    ]
    await kept.insert("loom.memory_records", records)
    assert await _history(1) == [(_rid(1), "active")]
    assert await _history(2, 3) == []


@_local
@pytest.mark.parametrize("deleted", [False, True], ids=["live row", "deleted row"])
async def test_a_row_labelled_high_after_its_record_keeps_the_record_out_of_the_next_read(
    stored: Stored, deleted: bool
) -> None:
    """A record written while its writer's row carried no label, then a newer version of
    that row labelled `high`, live or deleted. The record is served before that version
    and left out by a read after it, while that version is stored: the label is read at
    each read, so no record is written again. Fails when a read after that version serves
    the record, whether the version is live or deleted."""
    kept, _ = stored
    await kept.insert("loom.memory", [_memory(HIGH_KEY, 1)])
    await kept.insert("loom.memory_records", [_record(1, HIGH_KEY)])
    assert await _served() == [_rid(1)]
    assert await _history(1) == [(_rid(1), "active")]
    await kept.insert("loom.memory", [_memory(HIGH_KEY, 2, "high", deleted=deleted)])
    assert await _served() == await _served(as_of=LATER) == []
    assert await _history(1) == []


@_local
@pytest.mark.parametrize("again", ["lower level", "new memory id", "under the shadow"])
async def test_a_key_that_was_high_in_any_version_keeps_its_record_out_of_every_record_read(
    stored: Stored, again: str
) -> None:
    """A `high` row with a superseded and an active record, then a later version of the
    row that is not `high`: one that declares a lower level, a delete of the row and a
    write of its key again, which takes a new memory id, or a version of the row under
    the namespace's derived shadow while the `high` one stays under the namespace. Then a
    record written after that version. With the `high` version stored, no read serves any
    of the three records, before the later version or after it: memory.record.query with
    no time field and at a past time, memory.record.history, memory.record.conflicts and
    the search records leg. Fails when a read judges a record by the newest version of its
    writer's row alone."""
    kept, _ = stored
    await kept.insert("loom.memory", [_memory(HIGH_KEY, 1, "high")])
    records = [_record(1, HIGH_KEY, status="superseded"), _record(2, HIGH_KEY)]
    await kept.insert("loom.memory_records", records)
    await kept.insert("loom.memory_record_conflicts", [_conflict(1, HIGH_KEY, 1, 2)])
    assert await _served() == [] and await _history(1, 2) == []
    if again == "lower level":
        later = [_memory(HIGH_KEY, 2, "low")]
    elif again == "new memory id":
        later = [_memory(HIGH_KEY, 2, "high", deleted=True), _memory(HIGH_KEY, 3, life=2)]
    else:
        later = [_memory(HIGH_KEY, 2, "low", life=2, namespace=shadow_of(NS))]
    await kept.insert("loom.memory", later)
    # A record written at the key after that version.
    await kept.insert("loom.memory_records", [_record(5, HIGH_KEY)])
    assert await _served() == await _served(as_of=LATER) == []
    assert await _history(1, 2, 5) == []
    assert await _conflicts() == ([], False)
    assert await _leg_hits(kept) == []


@_local
async def test_a_high_version_under_the_derived_shadow_keeps_the_record_out(
    stored: Stored,
) -> None:
    """A writer's row at a key whose only `high` version is stored under the namespace's
    derived shadow, and that writer's record at the key under the namespace. No read serves
    the record, under a scope that reads no set of the shadow: a key is held under both
    names, and the versions judged do not follow what the request reads. Fails when the
    versions are read under the names the request's scope reads."""
    kept, _ = stored
    await kept.insert("loom.memory", [_memory(HIGH_KEY, 1, "high", namespace=shadow_of(NS))])
    await kept.insert("loom.memory_records", [_record(1, HIGH_KEY), _record(2, PLAIN_KEY)])
    assert await _served() == await _served(as_of=LATER) == [_rid(2)]
    assert await _history(1, 2) == [(_rid(2), "active")]
    assert await _leg_hits(kept) == [_rid(2)]


@_local
async def test_a_writer_with_no_high_version_at_a_key_another_writers_high_row_shares_is_served(
    stored: Stored,
) -> None:
    """Two writers' rows at one key, agent-a's `high` in an earlier version and agent-b's
    never, and a record of each writer there. Every read serves agent-b's record and none
    serves agent-a's. Fails when a key is judged by any writer's row, which would leave
    out a record whose own writer's row no version labels `high`."""
    kept, _ = stored
    rows = [_memory(HIGH_KEY, 1, "high"), _memory(HIGH_KEY, 2, "low")]
    await kept.insert("loom.memory", [*rows, _memory(HIGH_KEY, 1, agent="agent-b", life=3)])
    records = [_record(1, HIGH_KEY), _record(2, HIGH_KEY, agent="agent-b")]
    await kept.insert("loom.memory_records", records)
    assert await _served() == await _served(as_of=LATER) == [_rid(2)]
    assert await _history(1, 2) == [(_rid(2), "active")]
    assert await _leg_hits(kept) == [_rid(2)]


@_local
async def test_a_deleted_high_memorys_tombstoned_record_has_no_history(stored: Stored) -> None:
    """A deleted `high` row whose record its delete tombstoned, as a decision's delete
    does. memory.record.history serves a tombstoned version of any other record, and none
    of this one. Fails when a tombstoned version of the `high` key's record is served."""
    kept, _ = stored
    rows = [_memory(HIGH_KEY, 2, "high", deleted=True), _memory(PLAIN_KEY, 2, deleted=True)]
    await kept.insert("loom.memory", rows)
    records = [
        _record(1, PLAIN_KEY, status="tombstoned"),
        _record(2, HIGH_KEY, status="tombstoned"),
    ]
    await kept.insert("loom.memory_records", records)
    assert await _history(1, 2) == [(_rid(1), "tombstoned")]


@_local
async def test_conflicts_leave_out_one_whose_prior_or_incoming_record_is_of_a_high_memory(
    stored: Stored,
) -> None:
    """memory.record.conflicts over five conflicts. Two are at keys no row is `high` at.
    One is between two records of the `high` key. Two are at keys only one writer's row
    is `high` at: that writer wrote the prior record of one and the incoming record of
    the other. Only the first two are served, the three others take no place in a page,
    and `truncated` counts the served conflicts alone, with a key filter and without one.
    Fails when a conflict that quotes a value of a record of a `high` memory is listed,
    whether that record is its prior or its incoming one, or when one takes a place in a
    page or counts in `truncated`."""
    kept, _ = stored
    rows = [_memory(HIGH_KEY, 1, "high"), _memory(PLAIN_KEY, 1)]
    rows += [_memory(key, 1, "high") for key in ("vendor:prior", "vendor:incoming")]
    await kept.insert("loom.memory", rows)
    records = [
        _record(1, PLAIN_KEY, status="superseded"),
        _record(2, PLAIN_KEY),
        _record(3, HIGH_KEY, status="superseded"),
        _record(4, HIGH_KEY),
        _record(5, "vendor:prior", status="superseded"),
        _record(6, "vendor:prior", agent="agent-b"),
        _record(7, "vendor:incoming", status="superseded", agent="agent-b"),
        _record(8, "vendor:incoming"),
    ]
    await kept.insert("loom.memory_records", records)
    conflicts = [
        # The oldest, between two records ClickHouse holds no row of.
        _conflict(0, ROWLESS_KEY, 9, 10),
        _conflict(1, PLAIN_KEY, 1, 2),
        _conflict(2, HIGH_KEY, 3, 4),
        _conflict(3, "vendor:prior", 5, 6),
        _conflict(4, "vendor:incoming", 7, 8),
    ]
    await kept.insert("loom.memory_record_conflicts", conflicts)
    assert await _conflicts() == ([PLAIN_KEY, ROWLESS_KEY], False)
    # The three newest are left out: a page holds the newest served conflicts.
    assert await _conflicts(limit=2) == ([PLAIN_KEY, ROWLESS_KEY], False)
    assert await _conflicts(limit=1) == ([PLAIN_KEY], True)
    for key in (HIGH_KEY, "vendor:prior", "vendor:incoming"):
        assert await _conflicts(memory_key=key) == ([], False)
    assert await _conflicts(memory_key=PLAIN_KEY) == ([PLAIN_KEY], False)


@_local
async def test_the_search_records_leg_serves_no_hit_of_a_high_memorys_record(
    stored: Stored,
) -> None:
    """The search records leg over a record at the `high` key and one at the plain key,
    both matching the query's words. Only the plain key's record is a hit, and it is the
    hit of a leg cut to one, which the other record, the newer of the two, would rank
    first in. Fails when the leg serves the fields of a record whose writer's row is
    `high` as a hit's excerpt, or when such a record takes a served one's place in the
    leg."""
    kept, _ = stored
    await kept.insert("loom.memory", [_memory(HIGH_KEY, 1, "high"), _memory(PLAIN_KEY, 1)])
    await kept.insert("loom.memory_records", [_record(1, PLAIN_KEY), _record(2, HIGH_KEY)])
    for cut in ({}, {"limit": 1}):
        assert await _leg_hits(kept, **cut) == [_rid(1)]


@_local
async def test_a_search_of_one_agent_and_user_serves_no_hit_of_their_high_memorys_record(
    stored: Stored,
) -> None:
    """The search records leg of one agent's rows under one user, which reads the
    versions of the rows within those bounds alone. That writer holds a record at a key
    its row is `high` at, one at the plain key, and one at a key only another user's row
    is `high` at; the other user holds a record there too. The writer's records at the
    plain key and at the other user's key are the hits: the bounds leave the answer as it
    is. Fails when the versions read within the search's bounds miss the writer's own
    `high` row, when another user's row hides the writer's record, or when the bounded
    statement fails and the leg answers nothing."""
    kept, _ = stored
    theirs = "vendor:theirs"

    def of(user: str, row: dict[str, Any]) -> dict[str, Any]:
        return row | {"user_id": user}

    rows = [
        of("u1", _memory(HIGH_KEY, 1, "high")),
        of("u1", _memory(PLAIN_KEY, 1)),
        of("u1", _memory(theirs, 1)),
        of("u2", _memory(theirs, 1, "high")),
    ]
    await kept.insert("loom.memory", rows)
    records = [
        of("u1", _record(1, PLAIN_KEY)),
        of("u1", _record(2, HIGH_KEY)),
        of("u1", _record(3, theirs)),
        of("u2", _record(4, theirs)),
    ]
    await kept.insert("loom.memory_records", records)
    bounded = await labelled(_search(agent="agent-a", user_id="u1"))
    hits = await _search_memory_records(kept, bounded)
    assert sorted(hit.source_resource_id for hit in hits) == [_rid(1), _rid(3)]
    (leg,) = [sql for sql in kept.sent if "loom.memory_versions" in sql]
    assert "user_id = {user_id:String}" in _versions_read(leg)


# The keys of five records every reader is served, written in this order.
_SHOWN = [f"vendor:shown-{n}" for n in range(1, 6)]
# Each read of a world's records, as (its name, the limit it takes) asks it: what it
# serves and whether it says more matched.
_READS: dict[str, Callable[[KeptCH, int], Awaitable[Any]]] = {
    "query": lambda kept, limit: _page(limit=limit),
    "query at a record time": lambda kept, limit: _page(limit=limit, known_as_of=KNOWN),
    "query about a world time": lambda kept, limit: _page(limit=limit, as_of=LATER),
    "conflicts": lambda kept, limit: _conflicts(limit=limit),
    "search records leg": lambda kept, limit: _leg_hits(kept, limit=limit),
}


@_local
@pytest.mark.parametrize("read", sorted(_READS))
async def test_a_page_beside_records_of_a_high_memory_is_that_of_a_namespace_without_them(
    stored: Stored, read: str
) -> None:
    """Five records every reader is served, each with a conflict, read in pages of one,
    of three and of every record; then three newer records at keys whose writer's row is
    `high`, each with a newer conflict, which sort first in every read. Each read answers
    the second time what it answered the first: a full page of the served records, with
    the same `truncated`, and a query's coverage counts the same hits. Fails when such a
    record counts toward a read's `LIMIT`."""
    kept, _ = stored
    await kept.insert("loom.memory", [_memory(key, 1) for key in _SHOWN])
    for n, key in enumerate(_SHOWN, start=1):
        await kept.insert("loom.memory_records", [_record(n, key)])
        await kept.insert("loom.memory_record_conflicts", [_conflict(n, key, n, n)])
    limits = (1, 3, 50)
    before = [await _READS[read](kept, limit) for limit in limits]
    hits = (await _query()).coverage.legs[0].hits
    for n in (11, 12, 13):
        key = f"vendor:high-{n}"
        await kept.insert("loom.memory", [_memory(key, 1, "high"), _memory(key, 2)])
        await kept.insert("loom.memory_records", [_record(n, key)])
        await kept.insert("loom.memory_record_conflicts", [_conflict(n, key, n, n)])
    assert [await _READS[read](kept, limit) for limit in limits] == before
    assert (await _query()).coverage.legs[0].hits == hits == len(_SHOWN)
    assert len(before[-1] if read == "search records leg" else before[-1][0]) == len(_SHOWN)


# Each record read with a filter no record passes and with one only the `high` key's record
# passes: the record's rating, its id, its key, or a word only its fields hold.
_BY_FILTER: dict[str, tuple[Callable[[KeptCH], Awaitable[Any]], ...]] = {
    "query": (
        lambda kept: _page(filters={"rating": "none"}),
        lambda kept: _page(filters={"rating": "9"}),
    ),
    "query at a past time": (
        lambda kept: _page(as_of=LATER, filters={"rating": "none"}),
        lambda kept: _page(as_of=LATER, filters={"rating": "9"}),
    ),
    "history": (lambda kept: _history(9), lambda kept: _history(4)),
    "conflicts": (
        lambda kept: _conflicts(memory_key="vendor:none"),
        lambda kept: _conflicts(memory_key=HIGH_KEY),
    ),
    "search records leg": (
        lambda kept: _leg_hits(kept, "absent"),
        lambda kept: _leg_hits(kept, "high"),
    ),
}


@_local
@pytest.mark.parametrize("read", sorted(_BY_FILTER))
async def test_a_read_sends_the_same_statements_whether_or_not_a_high_memorys_record_matches(
    stored: Stored, read: str
) -> None:
    """Each record read as a request, twice: with a filter no record passes, and with one
    only the `high` key's record passes. Both answer nothing, send the same statements,
    in text and in count, and count the same statements in the request's store figures.
    Fails when what a read sends follows a record it does not serve."""
    kept, _ = stored
    await _four_records(kept)
    await kept.insert("loom.memory_record_fields", [_rating_row(4, "9"), _rating_row(1, "4")])
    await kept.insert("loom.memory_record_conflicts", [_conflict(1, HIGH_KEY, 4, 4)])
    sent: list[list[str]] = []
    counted: list[int] = []
    for asked in _BY_FILTER[read]:
        kept.sent.clear()
        with request_work.http_owner({}):
            work = request_work.begin()
            answer = await asked(kept)
        assert answer in ([], ([], False))
        sent.append(list(kept.sent))
        counted.append(work.ch_statements)
    assert sent[0] == sent[1] and len(sent[0]) >= 1
    assert counted[0] == counted[1]
    assert any("loom.memory_versions" in sql for sql in sent[0])


async def _rated(key: str, rating: str | None, agent: str = "agent-a", **sent: Any) -> Any:
    """memory.record.write of the vendor record at `key` by `agent`, rated `rating`, or
    with no rating field for None, with whatever else the write sends (`sent`)."""
    fields = {"name": RecordFieldInput(value="x")}
    if rating is not None:
        fields["rating"] = RecordFieldInput(value=rating)
    return await h.handle_memory_record_write(
        MemoryRecordWriteInput(
            org=ORG,
            namespace=NS,
            schema_name=SCHEMA,
            memory_key=key,
            agent=agent,
            fields=fields,
            **sent,
        )
    )


# Each record read that is admitted before its first statement, and a keyed record write,
# over the four records of `_four_records`.
_FIGURES_HELD: dict[str, Callable[[KeptCH], Awaitable[Any]]] = {
    "query": lambda kept: _page(),
    "query at a past time": lambda kept: _page(as_of=LATER),
    "history": lambda kept: _history(1),
    "conflicts": lambda kept: _conflicts(),
    "write": lambda kept: _rated(PLAIN_KEY, "5"),
}


@_local
@pytest.mark.parametrize("asked", sorted(_FIGURES_HELD))
async def test_a_record_read_and_a_keyed_write_hold_their_store_figures_back_in_any_org(
    stored: Stored, asked: str
) -> None:
    """Each record read and a keyed memory.record.write, as a request under the plain
    filter in an org that holds no labelled row. Each holds the request's store figures
    back: its statements read the records and the versions of their writers' memory rows
    whatever the org holds. Fails when a read or a keyed write decides its figures by the
    org's label state, and keeps them there."""
    kept, _ = stored
    await _four_records(kept)
    with request_work.http_owner({}):
        work = request_work.begin()
        await _FIGURES_HELD[asked](kept)
    assert work.store_parts_withheld


async def test_the_read_of_named_writers_versions_holds_the_store_figures_back_in_any_org(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`reads.high_identity_keys` as a request's read in an org that holds no labelled
    row: asked of a writer's key it holds the request's store figures back before its
    statement, and asked of no key it sends nothing and holds nothing back. Fails when
    the read decides the figures by the org's label state."""

    async def no_labelled_row(org: str) -> bool:
        return False

    class _NoVersion:
        async def query_all(self, sql: str, params: Any = None, **_: Any) -> list[Any]:
            return []

    monkeypatch.setattr(pg, "enabled", lambda: False)
    monkeypatch.setattr(label_scope, "_labels_possible", no_labelled_row)
    client: Any = _NoVersion()
    held: list[bool] = []
    for keys in ([], [(ORG, NS, "agent-a", "-", "-", HIGH_KEY)]):
        with request_work.http_owner({}):
            work = request_work.begin()
            assert await reads.high_identity_keys(ORG, NS, keys, ch=client) == set()
        held.append(work.store_parts_withheld)
    assert held == [False, True]


@_local
@pytest.mark.parametrize("writer", ["agent-a", "agent-b"], ids=["own record", "another writer"])
@pytest.mark.parametrize("rating", ["4", "5", None], ids=["same", "another", "left empty"])
async def test_a_write_over_a_high_memorys_record_answers_the_fold_of_a_first_write(
    stored: Stored, writer: str, rating: str | None
) -> None:
    """A rated record at a key whose writer's row was `high` in an earlier version, and at
    the plain key. Then a memory.record.write of each key by the first writer or another,
    with the same rating, with another, or with none. Over the first record the write
    answers the empty `fold` of a first write and stores no conflict row, whichever rating
    it sends, and counts the fields it states. Over the plain record the fold sorts each
    field, a changed rating stores a conflict row and the count holds a rating the record
    kept. Fails when the answer of a write over the first record, or what it stores
    beside the record, follows the rating it sends."""
    kept, _ = stored
    rows = [_memory(HIGH_KEY, 1, "high"), _memory(HIGH_KEY, 2, "low"), _memory(PLAIN_KEY, 1)]
    await kept.insert("loom.memory", rows)
    first = {key: await _rated(key, "4") for key in (HIGH_KEY, PLAIN_KEY)}
    over, plain = await _rated(HIGH_KEY, rating, writer), await _rated(PLAIN_KEY, rating, writer)
    assert over.fold == first[HIGH_KEY].fold == {}
    assert (over.conflicts, over.source_class) == (0, first[HIGH_KEY].source_class)
    assert (over.field_count, plain.field_count) == (1 if rating is None else 2, 2)
    told = {"4": "agreed", "5": "changed", None: "filled_from_prior"}[rating]
    assert plain.fold[told] and plain.fold["agreed"][:1] == ["name"]
    assert plain.conflicts == (1 if rating == "5" else 0)
    stored_conflicts = "SELECT memory_key FROM loom.memory_record_conflicts FINAL"
    held = [r["memory_key"] for r in await kept.query_all(stored_conflicts)]
    assert held == ([PLAIN_KEY] if rating == "5" else [])


async def _active_record(kept: KeptCH, key: str) -> dict[str, Any]:
    """The fields of the active record ClickHouse holds at `key`."""
    sql = (
        "SELECT record_json FROM loom.memory_records FINAL "
        "WHERE memory_key = {key:String} AND status = 'active'"
    )
    (row,) = await kept.query_all(sql, {"key": key})
    return dict(json.loads(row["record_json"]))


@_local
@pytest.mark.parametrize("writer", ["agent-a", "agent-b"], ids=["own record", "another writer"])
async def test_a_write_by_another_writer_keeps_no_value_of_a_high_memorys_record(
    stored: Stored, writer: str
) -> None:
    """A rated record at a key whose writer's row was `high` in an earlier version and at
    the plain key, then a memory.record.write of each key that sends no rating, by the
    first writer or by another. The record another writer writes at the first key holds
    no rating, and memory.record.query serves it so: no version of that writer's row is
    `high`. The first writer's own record keeps the rating and stays out of the read, and
    either writer's record at the plain key keeps it. Fails when another writer's record
    at the first key holds the rating."""
    kept, _ = stored
    rows = [_memory(HIGH_KEY, 1, "high"), _memory(HIGH_KEY, 2, "low"), _memory(PLAIN_KEY, 1)]
    await kept.insert("loom.memory", rows)
    for key in (HIGH_KEY, PLAIN_KEY):
        await _rated(key, "4")
    over, plain = await _rated(HIGH_KEY, None, writer), await _rated(PLAIN_KEY, None, writer)
    rated, unrated = {"name": "x", "rating": "4"}, {"name": "x"}
    own = writer == "agent-a"
    assert await _active_record(kept, PLAIN_KEY) == rated
    assert plain.fold["filled_from_prior"] == ["rating"]
    assert await _active_record(kept, HIGH_KEY) == (rated if own else unrated)
    assert over.fold == {}
    served = {r.memory_key: r.record for r in (await _query()).rows}
    assert served.get(HIGH_KEY) == (None if own else unrated)
    assert served[PLAIN_KEY] == rated


def _reply(out: Any) -> dict[str, Any]:
    """What a record write answered, less the id it minted and the key it was sent."""
    return dict(out.model_dump(exclude={"record_id", "memory_key"}))


async def _statuses(kept: KeptCH, key: str) -> dict[str, str]:
    """The status of each record ClickHouse holds at `key`, by record id."""
    sql = (
        "SELECT toString(record_id) AS rid, status FROM loom.memory_records FINAL "
        "WHERE memory_key = {key:String}"
    )
    return {str(r["rid"]): str(r["status"]) for r in await kept.query_all(sql, {"key": key})}


def _record_lock(monkeypatch: pytest.MonkeyPatch) -> None:
    """The key's record lock, which a write that sends `if_record_version` holds, taken
    in a lock table held in memory."""
    from tests.unit.test_memory_key_write_lock import FakeKeeper, _locks

    _locks(FakeKeeper(), monkeypatch)


@_local
@pytest.mark.parametrize("rating", ["4", "5", None], ids=["same", "another", "left empty"])
async def test_a_write_over_another_writers_record_of_a_high_memory_answers_as_a_first_write(
    stored: Stored, monkeypatch: pytest.MonkeyPatch, rating: str | None
) -> None:
    """agent-a's rated record at a key whose row was `high` in an earlier version, and a
    key that holds no record. A memory.record.write of each key by agent-b, with the same
    rating, another or none, answers the same reply apart from the record's id and key:
    no superseded record, the empty fold, no conflict and the fields it wrote. Sent with
    a version the key does not hold, it is refused at each key with the same 409, which
    names no current version. agent-a's record is superseded all the same. Fails when
    the reply names the record written over in `superseded_record_id`, or when the
    refusal names its version."""
    kept, _ = stored
    _record_lock(monkeypatch)
    empty = "vendor:empty"
    await kept.insert("loom.memory", [_memory(HIGH_KEY, 1, "high"), _memory(HIGH_KEY, 2, "low")])
    held = await _rated(HIGH_KEY, "4")
    refusals = []
    for key in (HIGH_KEY, empty):
        with pytest.raises(PreconditionFailedError) as refused:
            await _rated(key, rating, "agent-b", if_record_version="7")
        refusals.append(refused.value.to_detail())
    assert refusals[0] == refusals[1] and refusals[0]["current_version"] == ""
    over = await _rated(HIGH_KEY, rating, "agent-b", if_record_version="absent")
    first = await _rated(empty, rating, "agent-b", if_record_version="absent")
    assert _reply(over) == _reply(first)
    assert (over.superseded_record_id, over.fold, over.conflicts) == ("", {}, 0)
    assert over.field_count == (1 if rating is None else 2)
    # The key holds one active record: the one written over is closed.
    assert await _statuses(kept, HIGH_KEY) == {
        held.record_id: "superseded",
        over.record_id: "active",
    }


@_local
async def test_a_write_by_its_own_writer_over_a_high_memorys_record_names_that_record(
    stored: Stored, monkeypatch: pytest.MonkeyPatch
) -> None:
    """agent-a's rated record at a key whose row was `high` in an earlier version, and
    agent-a's own memory.record.write of the key. Sent "absent", the write is refused
    with a 409 that names the record's version; sent that version, it answers the record
    as the one it superseded, with the empty fold of a first write. Fails when a writer's
    own record reads as no record to that writer's write."""
    kept, _ = stored
    _record_lock(monkeypatch)
    await kept.insert("loom.memory", [_memory(HIGH_KEY, 1, "high"), _memory(HIGH_KEY, 2, "low")])
    held = await _rated(HIGH_KEY, "4")
    with pytest.raises(PreconditionFailedError) as refused:
        await _rated(HIGH_KEY, "5", if_record_version="absent")
    version = refused.value.extra["current_version"]
    assert version.isdigit()
    over = await _rated(HIGH_KEY, "5", if_record_version=version)
    assert (over.superseded_record_id, over.fold, over.conflicts) == (held.record_id, {}, 0)


async def test_a_record_read_without_its_writer_reads_as_no_record_to_a_write() -> None:
    """A rated record at a key, read without its writer's agent, user and session, and a
    memory.record.write of the key. The record is built with no writer, and the write
    takes it, without a statement, as another writer's record of a `high` memory: it
    reads the key as holding no record (`_survivor`). The same record read with the
    write's own writer stays the one the write folds onto. Fails when a record with no
    writer to judge it by is folded onto."""
    stored_row = {
        "rid": _rid(1),
        "record_json": json.dumps({"name": "x", "rating": "4"}),
        "created_at": WRITTEN,
        "namespace": NS,
    }
    prior = _active(stored_row)
    assert prior.writer is None and prior.user_id == ""
    write = MemoryRecordWriteInput(
        org=ORG,
        namespace=NS,
        schema_name=SCHEMA,
        memory_key=HIGH_KEY,
        agent="agent-a",
        fields={"name": RecordFieldInput(value="x")},
    )
    # No client: the write sends no statement to judge a record it read no writer of.
    assert await h._unserved(write, prior, HIGH_KEY, None) is True
    assert h._survivor(write, prior, unserved=True) is None
    own = prior._replace(writer=("agent-a", "-", "-"))
    assert h._survivor(write, own, unserved=True) is own
    assert h._survivor(write, prior._replace(writer=("agent-b", "-", "-")), unserved=False)


def _hypothesis(key: str, **fields: str) -> MemoryRecordWriteInput:
    """A write of agent-a's hypothesis record at `key`, of `fields`."""
    return MemoryRecordWriteInput(
        org=ORG,
        namespace=NS,
        schema_name=KINDS["hypothesis"].schema,
        memory_key=key,
        agent="agent-a",
        fields={name: RecordFieldInput(value=value) for name, value in fields.items()},
    )


@_local
async def test_a_hypothesis_write_over_a_high_memorys_record_counts_the_fields_it_states(
    stored: Stored, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A hypothesis record whose writer stated a status, at a key whose row was `high` in
    an earlier version and at the plain key, then a memory.record.write of each key by
    that writer that sends the statement alone. Each record written keeps the stated
    status, its time and who stated it. Over the first record the write counts the one
    field it states, as a first write of it does; over the plain record it counts the
    three kept fields too. Fails when the count of a write over the first record holds a
    field the write took from that record."""
    kept, _ = stored

    async def hypothesis_fields(org: str, ns: str, schema: Any) -> list[dict[str, Any]]:
        field = {"field_type": "string", "required": False, "enum_values": [], "identity": False}
        return [{**field, "field_name": name} for name in ("statement", *STATED_FIELDS)]

    monkeypatch.setattr(h, "_schema_fields", hypothesis_fields)
    rows = [_memory(HIGH_KEY, 1, "high"), _memory(HIGH_KEY, 2, "low"), _memory(PLAIN_KEY, 1)]
    await kept.insert("loom.memory", rows)
    stated = {"statement": "x", "stated_status": "supported", "stated_by": "agent-a"}
    for key in (HIGH_KEY, PLAIN_KEY):
        assert (await h.write_record(_hypothesis(key, **stated))).field_count == 3
    over = await h.handle_memory_record_write(_hypothesis(HIGH_KEY, statement="y"))
    plain = await h.handle_memory_record_write(_hypothesis(PLAIN_KEY, statement="y"))
    assert (over.field_count, over.fold, over.conflicts) == (1, {}, 0)
    assert plain.field_count == 4
    for key in (HIGH_KEY, PLAIN_KEY):
        written = await _active_record(kept, key)
        assert set(written) == {"statement", *STATED_FIELDS}
        assert (written["statement"], written["stated_status"]) == ("y", "supported")


@_local
async def test_a_write_over_a_high_memorys_record_sends_and_counts_the_same_either_way(
    stored: Stored,
) -> None:
    """Two memory.record.write requests by a record's own writer over its record at a key
    whose row was `high` in an earlier version: one that sends the rating, and one that
    leaves it empty, so the record it stores keeps the rating. Both count the same
    statements in the request's store figures. Fails when the two requests count
    different statements."""
    kept, _ = stored
    await kept.insert("loom.memory", [_memory(HIGH_KEY, 1, "high"), _memory(HIGH_KEY, 2, "low")])
    await _rated(HIGH_KEY, "4")
    summary = {"read_rows": 1, "read_bytes": 4096, "elapsed_ns": 1_000_000}
    counted: list[tuple[int, int]] = []
    query_all = kept.query_all

    async def noted(sql: str, params: Any = None, **kw: Any) -> list[Any]:
        request_work.note_ch_summary(summary)
        return await query_all(sql, params, **kw)

    kept.query_all = noted  # type: ignore[method-assign]
    for rating in ("4", None):
        with request_work.http_owner({}):
            work = request_work.begin()
            await _rated(HIGH_KEY, rating)
        counted.append((work.ch_statements, work.ch_read_bytes))
    assert counted[0] == counted[1] and counted[0][0] >= 1
    assert await _active_record(kept, HIGH_KEY) == {"name": "x", "rating": "4"}


def _versions_read(sql: str) -> str:
    """The read of `loom.memory_versions` inside `sql`, a statement that tests its records'
    writers against the versions labelled `high`: the subquery, up to the parenthesis that
    closes it."""
    start = sql.index("SELECT agent, user_id, session_id, memory_key")
    depth = 0
    for at, char in enumerate(sql[start:], start):
        depth += {"(": 1, ")": -1}.get(char, 0)
        if depth < 0:
            return sql[start:at]
    raise AssertionError("the read of the versions is a subquery")


def _keys_read(sql: str, params: dict[str, Any], setup: list[str]) -> tuple[str, int, int]:
    """The key columns the primary index of `sql` reads `loom.memory_versions` by after
    `setup`, and the granules it reads of those the table holds."""
    plan = "\n".join(r["explain"] for r in run(setup, f"EXPLAIN indexes = 1 {sql}", params))
    primary = plan.split("ReadFromMergeTree (loom.memory_versions)", 1)[1].split("PrimaryKey", 1)[1]
    granules = re.search(r"Granules: (\d+)/(\d+)", primary)
    assert granules is not None
    return primary.split("Condition", 1)[0], int(granules.group(1)), int(granules.group(2))


# 100,000 versions of memory rows of one namespace, none of them `high`, and as many
# records at the same keys.
_MANY_VERSIONS = (
    "INSERT INTO loom.memory_versions (org, namespace, agent, user_id, session_id, "
    "memory_key, version) SELECT 'o', 'n', 'agent-a', '-', '-', "
    "concat('k', toString(number)), 1 FROM numbers(100000)"
)
_MANY_RECORDS = (
    "INSERT INTO loom.memory_records (org, namespace, schema_name, memory_key, record_id, "
    "identity_agent, version) SELECT 'o', 'n', 'vendor', concat('k', toString(number)), "
    "generateUUIDv4(), 'agent-a', number FROM numbers(100000)"
)


@_local
async def test_a_read_that_names_a_key_reads_the_versions_of_its_writers_by_the_sort_key() -> None:
    """The read of the versions inside the statement memory.record.conflicts sends for one
    key, and the read of the versions of named writers' rows (`reads.high_identity_keys`),
    over 100,000 versions of memory rows of one namespace and as many records. Each reads
    `loom.memory_versions` by the table's sort key through the writers it names, a few
    granules of the hundreds the versions fill. The statement of a query, which names no
    key, tests the level first. Fails when a read at one key reads the namespace's whole
    range of versions."""
    setup = [ddl("memory_versions"), ddl("memory_records"), ddl("memory_record_conflicts")]
    setup += [_MANY_VERSIONS, _MANY_RECORDS]
    sent: list[tuple[str, dict[str, Any]]] = []

    class _Recorded:
        async def query_all(self, sql: str, params: Any = None, **_: Any) -> list[Any]:
            sent.append((sql, dict(params or {})))
            return []

    client: Any = _Recorded()
    asked = MemoryRecordConflictsInput(org=ORG, namespace=NS, schema_name=SCHEMA, memory_key="k7")
    await record_query.record_conflicts(asked, LabelScope(targets=(NS,)), ch=client)
    (conflicts, bound) = sent.pop()
    keys, read, held = _keys_read(_versions_read(conflicts), bound, setup)
    assert all(c in keys for c in ("org", "namespace", "agent", "memory_key"))
    assert read <= 3 < held
    identity = (ORG, NS, "agent-a", "-", "-", "k7")
    assert await reads.high_identity_keys(ORG, NS, [identity], ch=client) == set()
    (versions, wanted) = sent.pop()
    keys, read, held = _keys_read(versions, wanted, setup)
    assert all(c in keys for c in ("org", "namespace", "agent", "memory_key"))
    assert read <= 3 < held
    query = MemoryRecordQueryInput(org=ORG, namespace=NS, schema_name=SCHEMA)
    page, bound = record_query._build_record_query(query, LabelScope(targets=(NS,)))
    unkeyed = run(setup, f"EXPLAIN indexes = 1 {_versions_read(page)}", bound)
    plan = "\n".join(r["explain"] for r in unkeyed)
    assert re.search(r"Prewhere filter column:\s+sensitivity = 'high'", plan)


def test_the_term_reads_the_versions_under_both_names_of_the_key() -> None:
    """The condition that holds of a record of a `high` memory, over a table alias and
    over none. It tests the record's writer and key against the versions labelled `high`
    under the namespace and its derived shadow, whatever the request's scope reads, and
    never a record with no key. Fails when the names bound follow a label scope, or when a
    record with no key is tested against a row."""
    params: dict[str, Any] = {}
    term = record_writers.writer_high(NS, params, alias="r")
    assert params == {"high_names": [NS, shadow_of(NS)]}
    assert term.startswith("(r.memory_key != '' AND (r.identity_agent, r.user_id, r.session_id")
    assert "FROM loom.memory_versions" in term and "PREWHERE sensitivity = 'high'" in term
    assert "namespace IN {high_names:Array(String)}" in term
    bare = record_writers.writer_high(NS, {})
    assert bare.startswith("(memory_key != '' AND (identity_agent, user_id, session_id")


async def test_a_page_of_writers_is_asked_for_its_high_versions_a_slice_at_a_time(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`reads.high_identity_keys` over two writers' rows at 3,000 keys of 400 characters,
    of which the client answers one writer's first key as `high` in some version. Every
    statement binds a slice of the identities that fits one field, each identity is bound
    once, and the one key is answered. Fails when a long page binds its writers whole,
    which ClickHouse refuses past its field limit, or when a writer with no `high`
    version is answered for a key another writer's `high` row shares."""

    async def load(org: str, targets: tuple[str, ...] | None) -> LabelScope:
        return LabelScope(targets=targets)

    monkeypatch.setattr(pg, "enabled", lambda: False)
    monkeypatch.setattr(label_scope, "_loader", load)
    keys = [(ORG, NS, agent, "-", "-", f"{n}{'k' * 400}") for agent in "ab" for n in range(3000)]

    class _Versions:
        bound: list[list[Any]] = []

        async def query_all(self, sql: str, params: Any = None, **_: Any) -> list[dict[str, Any]]:
            assert "FROM loom.memory_versions" in sql and ch_params.fits(params["ids"])
            self.bound.append(list(params["ids"]))
            return [
                _memory(key, 1, agent=agent)
                for agent, _, _, key in params["ids"]
                if (agent, key) == ("a", keys[0][5])
            ]

    client: Any = _Versions()
    assert await reads.high_identity_keys(ORG, NS, keys, ch=client) == {keys[0]}
    bound = [tuple(i) for ids in client.bound for i in ids]
    assert len(client.bound) > 1 and sorted(bound) == sorted(k[2:] for k in keys)


@pytest.mark.parametrize("narrowed", [False, True], ids=["plain scope", "narrowing scope"])
async def test_under_postgres_a_query_tests_the_writers_rows_sensitivity_in_sql(
    monkeypatch: pytest.MonkeyPatch, narrowed: bool
) -> None:
    """Under Postgres, memory.record.query's hydration sends one statement that tests the
    sensitivity stored on the memory head of each head's writer at its key, under either
    name the key is held under, under a scope that leaves out no row and under one that
    does, and keeps the heads the test does not hold of. Fails when a head whose writer's
    row is `high` in the authority is served by the query."""
    statements: list[str] = []

    async def load(org: str, targets: tuple[str, ...] | None) -> LabelScope:
        unheld = {NS: (_REMOVAL,)} if narrowed else {}
        return LabelScope(targets=targets, unheld=unheld)

    async def fetch(sql: str, *args: Any) -> list[dict[str, Any]]:
        statements.append(sql)
        return []

    monkeypatch.setattr(label_scope, "_loader", load)
    monkeypatch.setattr(pg, "fetch", fetch)
    await pg_records.heads_by_ids(ORG, NS, [_rid(1)])
    (sql,) = statements
    high = pg_records._WRITER_HIGH
    assert "m.row->>'sensitivity' = 'high'" in high and "m.memory_key = r.memory_key" in high
    assert shadow_of("") in high
    assert f"AND NOT {high}" in sql
    label_test = pg_records._WRITER_HIDDEN.split("{admits}")[0]
    assert (label_test in sql) == narrowed


async def test_under_postgres_a_history_drops_the_versions_of_a_record_of_a_high_memory(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """memory.record.history's read under Postgres of three records whose versions
    ClickHouse answers, none of them of a writer it holds a `high` version of. The first
    is its key's active record and the second a superseded one, and the authority holds
    the memory head of each one's writer at its key as `high`. No row of the third's
    writer is. The versions of the third are served and none of the others. The
    authority is asked once, after the ClickHouse statement, of the writers' rows at the
    keys of the versions it answered, and both ClickHouse statements are sent whatever
    Postgres answered. Fails when a history serves a version of a record whose writer's
    row the authority holds as `high`, active or superseded, when the authority is asked
    of those rows before the statement answered, or when the statements it sends to
    ClickHouse follow what Postgres answered."""
    hidden, closed, shown = _rid(1), _rid(2), _rid(3)
    version = {"schema_name": SCHEMA, "mid": "", "record_json": "{}", "version": "5"}
    version |= {"identity_agent": "agent-a", "user_id": "-", "session_id": "-"}
    versions = [
        version | {"rid": hidden, "memory_key": HIGH_KEY, "status": "active"},
        version | {"rid": closed, "memory_key": "vendor:closed", "status": "superseded"},
        version | {"rid": shown, "memory_key": PLAIN_KEY, "status": "active"},
    ]
    sent: list[str] = []
    asked: list[tuple[set[str], int]] = []

    class _CH:
        async def query_all(self, sql: str, params: Any = None, **_: Any) -> list[Any]:
            sent.append(sql)
            return list(versions) if "memory_record_versions FINAL" in sql else []

    async def load(org: str, targets: tuple[str, ...] | None) -> LabelScope:
        return LabelScope(targets=targets)

    async def high_writers(org: str, namespace: str, keys: Any) -> set[Any]:
        # The keys asked of, and how many ClickHouse statements were sent before.
        asked.append((set(keys), len(sent)))
        return {("agent-a", "-", "-", HIGH_KEY), ("agent-a", "-", "-", "vendor:closed")}

    async def no_other_statement(sql: str, *args: Any) -> list[Any]:
        raise AssertionError("the history asks the authority of the writers' heads alone")

    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(pg, "fetch", no_other_statement)
    monkeypatch.setattr(label_scope, "_loader", load)
    monkeypatch.setattr(pg_records, "high_writers", high_writers)
    monkeypatch.setattr(h, "get_client", _CH)
    rows, _ = await h._record_rows(ORG, NS, [hidden, closed, shown], history=True)
    assert [r["rid"] for r in rows] == [shown]
    assert asked == [({HIGH_KEY, "vendor:closed", PLAIN_KEY}, 1)]
    assert len(sent) == 2 and "loom.memory_versions" in sent[0]


# Each read whose statement serves records from ClickHouse, with what it answers of a
# record at the plain key and a newer one at another key: while the authority holds no
# `high` head, and once the head of the second record's writer at its key is `high` there.
_BY_HEAD: dict[str, tuple[Callable[[KeptCH], Awaitable[Any]], Any, Any]] = {
    "query about a world time": (
        lambda kept: _served(as_of=LATER),
        [_rid(2), _rid(1)],
        [_rid(1)],
    ),
    "query at a record time": (
        lambda kept: _served(known_as_of=KNOWN),
        [_rid(2), _rid(1)],
        [_rid(1)],
    ),
    "history": (
        lambda kept: _history(1, 2),
        [(_rid(1), "active"), (_rid(2), "active")],
        [(_rid(1), "active")],
    ),
    "conflicts": (
        lambda kept: _conflicts(),
        ([HIGH_KEY, PLAIN_KEY], False),
        ([PLAIN_KEY], False),
    ),
    "search records leg": (lambda kept: _leg_hits(kept), [_rid(2), _rid(1)], [_rid(1)]),
}


@_local
@pytest.mark.parametrize("read", sorted(_BY_HEAD))
async def test_under_postgres_a_read_drops_the_record_of_a_writer_whose_head_is_high(
    stored: Stored, monkeypatch: pytest.MonkeyPatch, read: str
) -> None:
    """Under the Postgres authority, a record at the plain key and a newer one at a key
    its writer's memory row ClickHouse holds no `high` version of, each with a conflict.
    Each read whose statement serves records from ClickHouse serves both while the
    authority holds no `high` head. Once the head of the second record's writer at its
    key is `high` there, the read serves the first alone, having asked the authority of
    the writers' rows at the keys its statement answered. Fails when a read serves a
    record whose writer's row is `high` in the authority and in no version ClickHouse
    holds."""
    kept, _ = stored
    await kept.insert("loom.memory", [_memory(HIGH_KEY, 1), _memory(PLAIN_KEY, 1)])
    await kept.insert("loom.memory_records", [_record(1, PLAIN_KEY), _record(2, HIGH_KEY)])
    conflicts = [_conflict(1, PLAIN_KEY, 1, 1), _conflict(2, HIGH_KEY, 2, 2)]
    await kept.insert("loom.memory_record_conflicts", conflicts)
    high: set[tuple[str, str, str, str]] = set()
    asked: set[str] = set()

    async def high_writers(org: str, namespace: str, keys: Any) -> set[Any]:
        asked.update(keys)
        return high

    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(pg_records, "high_writers", high_writers)
    asks, both, plain = _BY_HEAD[read]
    assert await asks(kept) == both
    high.add(("agent-a", "-", "-", HIGH_KEY))
    assert await asks(kept) == plain
    assert asked == {PLAIN_KEY, HIGH_KEY}


@_local
async def test_under_postgres_a_conflict_page_that_drops_a_row_says_whether_more_follow(
    stored: Stored, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Under the Postgres authority, four conflicts read in a page of two, the newest
    between records whose writer's memory head is `high` there and in no version
    ClickHouse holds. The page serves the second newest alone, the one row of its two
    the authority keeps, and says more follow, as the two older conflicts do. Fails when
    a row past the page is served without being judged, or when a page that dropped a
    row says nothing follows while a conflict does."""
    kept, _ = stored
    keys = [f"vendor:shown-{n}" for n in (1, 2, 3)] + [HIGH_KEY]
    await kept.insert("loom.memory", [_memory(key, 1) for key in keys])
    for n, key in enumerate(keys, start=1):
        await kept.insert("loom.memory_records", [_record(n, key)])
        await kept.insert("loom.memory_record_conflicts", [_conflict(n, key, n, n)])

    async def high_writers(org: str, namespace: str, asked: Any) -> set[Any]:
        return {("agent-a", "-", "-", HIGH_KEY)}

    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(pg_records, "high_writers", high_writers)
    assert await _conflicts(limit=2) == ([keys[2]], True)
    assert await _conflicts() == ([keys[2], keys[1], keys[0]], False)


async def test_under_postgres_the_writers_heads_are_read_by_key_in_one_statement(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`pg_records.high_writers` over two keys, one named twice, and an empty key. It
    sends one statement that reads the memory heads at the two keys under either name a
    key is held under and keeps those stored as `high`, and answers each head's writer
    and key. With no key to ask of it sends nothing. Fails when the statement follows the
    request's label scope, reads a head at a key no record was answered at, or is sent
    for a page of records with no key."""
    statements: list[tuple[str, tuple[Any, ...]]] = []
    head = {"agent": "agent-a", "user_id": "-", "session_id": "-", "memory_key": HIGH_KEY}

    async def fetch(sql: str, *args: Any) -> list[dict[str, Any]]:
        statements.append((sql, args))
        return [head]

    monkeypatch.setattr(pg, "fetch", fetch)
    keys = [PLAIN_KEY, HIGH_KEY, "", PLAIN_KEY]
    assert await pg_records.high_writers(ORG, NS, keys) == {("agent-a", "-", "-", HIGH_KEY)}
    ((sql, args),) = statements
    assert "FROM loom.memory_current m" in sql and "m.row->>'sensitivity' = 'high'" in sql
    assert args == (ORG, [NS, shadow_of(NS)], [HIGH_KEY, PLAIN_KEY])
    assert await pg_records.high_writers(ORG, NS, [""]) == set()
    assert len(statements) == 1


@pytest.mark.parametrize("authority", [False, True], ids=["clickhouse", "postgres"])
async def test_a_reads_rows_are_judged_by_the_authoritys_heads_under_postgres_alone(
    monkeypatch: pytest.MonkeyPatch, authority: bool
) -> None:
    """`record_query.served_by_authority` over three rows: two writers' records at one
    key, of which the authority holds the first writer's head as `high`, and a record
    with no key. Under Postgres the first writer's row is dropped and the others kept,
    whichever column names the key; under ClickHouse every row is kept and the authority
    is not asked. Fails when another writer's `high` head at a key hides a record, or
    when a read under ClickHouse asks Postgres."""
    asked: list[set[str]] = []

    async def high_writers(org: str, namespace: str, keys: Any) -> set[Any]:
        asked.append(set(keys))
        return {("agent-a", "-", "-", HIGH_KEY)}

    monkeypatch.setattr(pg, "enabled", lambda: authority)
    monkeypatch.setattr(pg_records, "high_writers", high_writers)
    for column in ("memory_key", "parent_memory_key"):
        writer = {"user_id": "-", "session_id": "-"}
        rows = [
            writer | {"identity_agent": "agent-a", column: HIGH_KEY},
            writer | {"identity_agent": "agent-b", column: HIGH_KEY},
            writer | {"identity_agent": "agent-a", column: ""},
        ]
        served = await record_query.served_by_authority(ORG, NS, rows, key=column)
        assert served == (rows[1:] if authority else rows)
    assert asked == ([{HIGH_KEY, ""}] * 2 if authority else [])
    assert await record_query.served_by_authority(ORG, NS, []) == []
    assert len(asked) == (2 if authority else 0)

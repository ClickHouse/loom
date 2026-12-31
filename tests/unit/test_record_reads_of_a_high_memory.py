"""A record read serves no typed record of a memory whose row is `high`.

A record written for a memory (its key, with its writer's agent, user and session) is
judged by the newest version of that writer's memory row at the key, deleted or not.
While that row's sensitivity is `high`, memory.record.query (with no time field and with
one), memory.record.history, memory.record.conflicts and the search records leg leave
the record out of what they match, whatever its status and whatever the request's label
scope reads, and a record write over it quotes no value of it and, by another writer,
keeps none. A record with no key, or whose writer has no row at the key, has no row to
be `high`. The statements run on clickhouse-local over the real table definitions."""

from __future__ import annotations

import json
import re
from dataclasses import replace
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any
from uuid import UUID

import pytest

from server.core import ch_params, label_scope, pg
from server.core.label_scope import LabelScope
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
from server.memory.domain.search_types import SearchQuery
from server.memory.store import pg_memory, pg_records, record_query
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


def _rid(n: int) -> str:
    return f"0000000{n}-1111-4111-8111-111111111111"


def _memory(
    key: str, version: int, sensitivity: str = "", *, agent: str = "agent-a", deleted: bool = False
) -> dict[str, Any]:
    """A version of `agent`'s memory row at `key`, labelled `sensitivity`."""
    return {
        "org": ORG,
        "namespace": NS,
        "agent": agent,
        "user_id": "-",
        "session_id": "-",
        "memory_key": key,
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
    schema: str = SCHEMA,
    rating: str = "4",
    valid_at: datetime | None = None,
) -> dict[str, Any]:
    """Record `n` of `schema` at `key`, written by `agent` and rated `rating`: its row in
    `loom.memory_records`, updated `n` seconds after WRITTEN."""
    return {
        "record_id": _rid(n),
        "org": ORG,
        "namespace": NS,
        "schema_id": str(UUID(int=7)),
        "schema_name": schema,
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


@pytest.fixture
def stored(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[KeptCH, list[LabelScope]]:
    """`loom.memory` and the record tables on clickhouse-local under the ClickHouse
    authority, a vendor schema of an identity `name` and a `rating`, and the label scope
    every read takes, `reader[0]`: the plain filter until a test narrows it."""
    kept = KeptCH(
        tmp_path,
        ddl("memory"),
        ddl("memory_records"),
        ddl("memory_record_versions"),
        view("memory_record_versions_mv"),
        ddl("memory_record_fields"),
        ddl("memory_record_conflicts"),
    )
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

    monkeypatch.setattr(pg, "enabled", lambda: False)
    monkeypatch.setattr(label_scope, "_loader", load)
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


async def _served(**asked: Any) -> list[str]:
    """The ids memory.record.query serves of the vendor schema, newest update first."""
    return [r.record_id for r in (await _query(**asked)).rows]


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
async def test_a_query_serves_no_record_of_a_high_memory(
    stored: tuple[KeptCH, list[LabelScope]], narrowed: bool
) -> None:
    """memory.record.query over four records, under a scope that leaves out no row of the
    namespace and under one that leaves out a removal none of the rows carries. The record
    at the key whose writer's row is `high` is in no page, whatever the limit, and a filter
    only its value passes answers nothing. The record of a row that is not `high`, the
    record with no key and the record whose writer has no row at the key are served. The
    hidden record is out of the match too: it takes no place in a page of one, and a
    predicate it passes beside one served record answers that record with nothing cut.
    Fails when the record is served whole to a reader the row's own reads leave the value
    out for, when only a request whose label scope narrows judges it, or when a page's
    length or `truncated` says whether the record's value passed a filter."""
    kept, reader = stored
    await _four_records(kept)
    await kept.insert("loom.memory_record_fields", [_rating_row(4, "9"), _rating_row(1, "4")])
    if narrowed:
        reader[0] = _LACKING
    out = await _query()
    assert [r.record_id for r in out.rows] == [_rid(3), _rid(2), _rid(1)]
    assert out.coverage is not None and out.coverage.legs[0].hits == 3
    for limit in (1, 2, 3, 4):
        assert _rid(4) not in await _served(limit=limit)
    # The newest record is the hidden one: a page of one holds the newest served record.
    first = await _query(limit=1)
    assert ([r.record_id for r in first.rows], first.truncated) == ([_rid(3)], True)
    # Two records pass the predicate, the hidden one and one served: nothing is cut.
    passed = [{"field": "rating", "op": "gte", "string": "4"}]
    both = await _query(predicates=passed, limit=1)
    assert ([r.record_id for r in both.rows], both.truncated) == ([_rid(1)], False)
    only_hidden = await _query(filters={"rating": "9"})
    assert (only_hidden.rows, only_hidden.truncated) == ([], False)
    assert await _served(filters={"rating": "4"}) == [_rid(1)]


@_local
async def test_a_query_with_a_time_field_serves_no_record_of_a_high_memory(
    stored: tuple[KeptCH, list[LabelScope]],
) -> None:
    """memory.record.query about a world time, at which the `high` key's record is one a
    later record superseded, and about a later one, at which it is the key's active
    record. Neither is served, and the plain key's record is, in a page of one too, with
    nothing cut. Fails when a read from the version history serves the record the row's
    `high` label hides at present, serves the superseded one because only a key's active
    record is judged, or counts the hidden record in the page or in `truncated`."""
    kept, _ = stored
    await kept.insert("loom.memory", [_memory(HIGH_KEY, 1, "high"), _memory(PLAIN_KEY, 1)])
    early, late = datetime(2026, 1, 1), datetime(2090, 1, 1)
    records = [
        _record(1, PLAIN_KEY, valid_at=early),
        _record(2, HIGH_KEY, status="superseded", valid_at=early),
        _record(3, HIGH_KEY, valid_at=late),
    ]
    await kept.insert("loom.memory_records", records)
    for asked in (datetime(2080, 1, 1), datetime(2100, 1, 1)):
        assert await _served(as_of=asked) == [_rid(1)]
        one = await _query(as_of=asked, limit=1)
        assert ([r.record_id for r in one.rows], one.truncated) == ([_rid(1)], False)


@_local
async def test_a_history_serves_no_version_of_a_record_of_a_high_memory(
    stored: tuple[KeptCH, list[LabelScope]],
) -> None:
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
async def test_a_row_labelled_high_after_its_record_hides_the_record_from_the_next_read(
    stored: tuple[KeptCH, list[LabelScope]], deleted: bool
) -> None:
    """A record written while its writer's row carried no label, then a newer version of
    that row labelled `high`, as the sensitivity sweep or a later memory.set writes it,
    live or deleted. The record is served before that version and by no read after it:
    the label is read at each read, so no record is written again. Fails when the record
    stays served until its key's next record write, or when a deleted `high` row lets its
    record back in."""
    kept, _ = stored
    await kept.insert("loom.memory", [_memory(HIGH_KEY, 1)])
    await kept.insert("loom.memory_records", [_record(1, HIGH_KEY)])
    assert await _served() == [_rid(1)]
    assert await _history(1) == [(_rid(1), "active")]
    await kept.insert("loom.memory", [_memory(HIGH_KEY, 2, "high", deleted=deleted)])
    assert await _served() == await _served(as_of=datetime(2100, 1, 1)) == []
    assert await _history(1) == []


@_local
async def test_a_row_written_again_below_high_lets_its_record_back_into_the_reads(
    stored: tuple[KeptCH, list[LabelScope]],
) -> None:
    """A `high` row with a superseded and an active record, then a newer version of the
    row that declares a lower level, as a memory.set that sends one writes it. Both
    records are hidden before that version and served after it, the one written while the
    row was `high` included: the newest version of the row decides, and a record read
    holds no key `high` over its history, as the security page states. Fails when the
    rule a record read applies differs from the one that page documents."""
    kept, _ = stored
    await kept.insert("loom.memory", [_memory(HIGH_KEY, 1, "high")])
    records = [_record(1, HIGH_KEY, status="superseded"), _record(2, HIGH_KEY)]
    await kept.insert("loom.memory_records", records)
    assert await _served() == [] and await _history(1, 2) == []
    await kept.insert("loom.memory", [_memory(HIGH_KEY, 2, "low")])
    assert await _served() == [_rid(2)]
    assert await _history(1, 2) == [(_rid(1), "superseded"), (_rid(2), "active")]


@_local
async def test_a_deleted_high_memorys_tombstoned_record_has_no_history(
    stored: tuple[KeptCH, list[LabelScope]],
) -> None:
    """A deleted `high` row whose record its delete tombstoned, as a decision's delete
    does. memory.record.history serves a tombstoned version of any other record, and none
    of this one. Fails when only a key's active record is judged by its writer's row."""
    kept, _ = stored
    rows = [_memory(HIGH_KEY, 2, "high", deleted=True), _memory(PLAIN_KEY, 2, deleted=True)]
    await kept.insert("loom.memory", rows)
    records = [
        _record(1, PLAIN_KEY, status="tombstoned"),
        _record(2, HIGH_KEY, status="tombstoned"),
    ]
    await kept.insert("loom.memory_records", records)
    assert await _history(1, 2) == [(_rid(1), "tombstoned")]


async def _conflicts(**asked: Any) -> tuple[list[str], bool]:
    """The keys of the conflicts memory.record.conflicts serves, newest detection first,
    and whether it says more matched."""
    out = await h.handle_memory_record_conflicts(
        MemoryRecordConflictsInput(org=ORG, namespace=NS, **asked)
    )
    return [r.memory_key for r in out.rows], out.truncated


@_local
async def test_conflicts_leave_out_one_whose_prior_or_incoming_record_is_hidden(
    stored: tuple[KeptCH, list[LabelScope]],
) -> None:
    """memory.record.conflicts over five conflicts. Two are at keys no row is `high` at.
    One is between two records of the `high` key. Two are at keys only one writer's row
    is `high` at: that writer wrote the prior record of one and the incoming record of
    the other. Only the first two are served, the three hidden ones take no place in a
    page, and `truncated` counts the served conflicts alone. Fails when a conflict quotes
    a value of a record no record read serves (a prior record is superseded by the write
    that recorded the conflict, so a check of active records alone would serve every one
    of them), or when a page's length or `truncated` says a hidden conflict exists."""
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
    # The three newest are hidden: a page holds the newest served conflicts.
    assert await _conflicts(limit=2) == ([PLAIN_KEY, ROWLESS_KEY], False)
    assert await _conflicts(limit=1) == ([PLAIN_KEY], True)
    assert await _conflicts(memory_key=HIGH_KEY) == ([], False)


@_local
async def test_the_search_records_leg_drops_the_hit_of_a_high_memorys_record(
    stored: tuple[KeptCH, list[LabelScope]],
) -> None:
    """The search records leg over a record at the `high` key and one at the plain key,
    both matching the query's words. Only the plain key's record is a hit, and it is the
    hit of a leg cut to one, which the hidden record, the newer of the two, would rank
    first in. Fails when the leg serves the fields of a record whose writer's row is
    `high` as a hit's excerpt, which memory.search answers, memory.ask sends its model and
    a context pack carries, or when a hidden record takes a served one's place in the
    leg, so the hits say whether its fields hold the query's words."""
    kept, _ = stored
    await kept.insert("loom.memory", [_memory(HIGH_KEY, 1, "high"), _memory(PLAIN_KEY, 1)])
    await kept.insert("loom.memory_records", [_record(1, PLAIN_KEY), _record(2, HIGH_KEY)])
    q = SearchQuery(
        org=ORG,
        namespace=NS,
        scope="private",
        agent="agent-a",
        embedding_model="m",
        query_vec=[],
        top_k=10,
        query_text="vendor rating",
    )
    for cut in ({}, {"limit": 1}):
        hits = await _search_memory_records(kept, await labelled(q), **cut)
        assert [hit.source_resource_id for hit in hits] == [_rid(1)]


async def _rated(key: str, rating: str | None, agent: str = "agent-a") -> Any:
    """memory.record.write of the vendor record at `key` by `agent`, rated `rating`, or
    with no rating field for None."""
    fields = {"name": RecordFieldInput(value="x")}
    if rating is not None:
        fields["rating"] = RecordFieldInput(value=rating)
    return await h.handle_memory_record_write(
        MemoryRecordWriteInput(
            org=ORG, namespace=NS, schema_name=SCHEMA, memory_key=key, agent=agent, fields=fields
        )
    )


@_local
@pytest.mark.parametrize("writer", ["agent-a", "agent-b"], ids=["own record", "another writer"])
async def test_a_fold_quotes_no_value_of_a_high_memorys_record(
    stored: tuple[KeptCH, list[LabelScope]], writer: str
) -> None:
    """Two memory.record.write calls with different ratings at the `high` key and at the
    plain key; the second write of each key is the first writer's own or another
    writer's. The fold over the `high` key's record names the changed field and the
    incoming value, and no prior value, and stores no conflict row. The fold over the
    plain key's record quotes both and stores one. Fails when a write answers the value of
    a record no record read serves, or stores it in a conflict row, which holds no label
    and no sensitivity and outlasts the row's level."""
    kept, _ = stored
    await kept.insert("loom.memory", [_memory(HIGH_KEY, 1, "high"), _memory(PLAIN_KEY, 1)])
    for key in (HIGH_KEY, PLAIN_KEY):
        await _rated(key, "4")
    hidden, plain = await _rated(HIGH_KEY, "5", writer), await _rated(PLAIN_KEY, "5", writer)
    assert hidden.fold["changed"] == [{"field": "rating", "prior": None, "incoming": "5"}]
    assert plain.fold["changed"] == [{"field": "rating", "prior": "4", "incoming": "5"}]
    assert hidden.fold["agreed"] == plain.fold["agreed"] == ["name"]
    assert hidden.superseded_record_id and plain.superseded_record_id
    assert (hidden.conflicts, plain.conflicts) == (0, 1)
    stored_conflicts = "SELECT memory_key FROM loom.memory_record_conflicts FINAL"
    assert [r["memory_key"] for r in await kept.query_all(stored_conflicts)] == [PLAIN_KEY]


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
    stored: tuple[KeptCH, list[LabelScope]], writer: str
) -> None:
    """A rated record at the `high` key and at the plain key, then a memory.record.write
    of each key that sends no rating, by the first writer or by another. The record
    another writer writes at the `high` key holds no rating, and memory.record.query
    serves it so: that writer has no `high` row at the key, so reads judge the record
    served. The first writer's own record keeps the rating and stays hidden, and either
    writer's record at the plain key keeps it. Fails when a write that leaves a field
    empty copies the value of a record no record read serves into one every reader of
    the namespace is served."""
    kept, _ = stored
    await kept.insert("loom.memory", [_memory(HIGH_KEY, 1, "high"), _memory(PLAIN_KEY, 1)])
    for key in (HIGH_KEY, PLAIN_KEY):
        await _rated(key, "4")
    hidden, plain = await _rated(HIGH_KEY, None, writer), await _rated(PLAIN_KEY, None, writer)
    rated, unrated = {"name": "x", "rating": "4"}, {"name": "x"}
    own = writer == "agent-a"
    assert await _active_record(kept, PLAIN_KEY) == rated
    assert plain.fold["filled_from_prior"] == ["rating"]
    assert await _active_record(kept, HIGH_KEY) == (rated if own else unrated)
    assert hidden.fold["filled_from_prior"] == (["rating"] if own else [])
    served = {r.memory_key: r.record for r in (await _query()).rows}
    assert served.get(HIGH_KEY) == (None if own else unrated)
    assert served[PLAIN_KEY] == rated


def _keys_read(sql: str, params: dict[str, Any], setup: list[str]) -> tuple[str, int, int]:
    """The key columns the primary index of `sql` reads by after `setup`, and the granules
    it reads of those its table holds."""
    plan = "\n".join(r["explain"] for r in run(setup, f"EXPLAIN indexes = 1 {sql}", params))
    primary = plan.split("PrimaryKey", 1)[1]
    granules = re.search(r"Granules: (\d+)/(\d+)", primary)
    assert granules is not None
    return primary.split("Condition", 1)[0], int(granules.group(1)), int(granules.group(2))


class _Sent:
    """A client that keeps each statement `record_query.hidden_records` sends with its
    parameters, and answers the writers statement with `writers`."""

    def __init__(self, *writers: dict[str, Any]) -> None:
        self.writers = list(writers)
        self.sent: list[tuple[str, dict[str, Any]]] = []

    async def query_all(self, sql: str, params: Any = None, **_: Any) -> list[dict[str, Any]]:
        self.sent.append((sql, dict(params or {})))
        return self.writers if "FROM loom.memory_records FINAL" in sql else []


@pytest.fixture
def plain_scope(monkeypatch: pytest.MonkeyPatch) -> None:
    """The ClickHouse authority, and a label scope that leaves out no row."""

    async def load(org: str, targets: tuple[str, ...] | None) -> LabelScope:
        return LabelScope(targets=targets)

    monkeypatch.setattr(pg, "enabled", lambda: False)
    monkeypatch.setattr(label_scope, "_loader", load)


@_local
async def test_the_check_reads_the_records_and_their_writers_rows_by_key(
    plain_scope: None,
) -> None:
    """The two statements `record_query.hidden_records` sends for a page, as it sends
    them, over 100,000 records and as many memory rows of one namespace: the records'
    writers by the page's schema and keys, and those writers' rows by their identity
    keys. Each reads by its table's sort key and a few granules of the dozen the rows
    fill. Fails when a record read, which sends both for every page, reads the
    namespace's whole range."""
    written = ((1, "k1"), (2, "k2"))
    client: Any = _Sent(
        *(_memory(key, 1) | {"rid": _rid(n), "by_label": True} for n, key in written)
    )
    page = {"schema_names": [SCHEMA], "memory_keys": ["k1", "k2"]}
    await record_query.hidden_records(ORG, NS, [_rid(1), _rid(2)], **page, ch=client)
    (writers, asked), (heads, wanted) = client.sent
    records = (
        "INSERT INTO loom.memory_records (org, namespace, schema_name, memory_key, record_id, "
        "identity_agent, version) SELECT 'o', 'n', 'vendor', concat('k', toString(number)), "
        "generateUUIDv4(), 'agent-a', number FROM numbers(100000)"
    )
    keys, read, held = _keys_read(writers, asked, [ddl("memory_records"), records])
    assert all(c in keys for c in ("org", "namespace", "schema_name", "memory_key"))
    assert read <= 3 < held
    memory = (
        "INSERT INTO loom.memory (org, namespace, agent, user_id, session_id, memory_key, "
        "version) SELECT 'o', 'n', 'agent-a', '-', '-', concat('k', toString(number)), 1 "
        "FROM numbers(100000)"
    )
    assert len(wanted["keys"]) == 2
    keys, read, held = _keys_read(heads, wanted, [ddl("memory"), memory])
    assert all(c in keys for c in ("org", "namespace", "agent", "memory_key"))
    assert read <= 3 < held


async def test_the_check_binds_a_long_page_a_slice_at_a_time(plain_scope: None) -> None:
    """`record_query.hidden_records` over 2,000 record ids, as a conflicts page of 1,000
    names, at three keys of 30,000 characters. Every statement's ids and keys each fit
    one bound field, and each slice of the keys is read with every id. Fails when a long
    page binds its ids or its keys whole, which ClickHouse refuses past its field
    limit."""
    ids = [str(UUID(int=n)) for n in range(1, 2001)]
    long_keys = [f"{n}{'k' * 30_000}" for n in range(3)]
    client: Any = _Sent()
    hidden = await record_query.hidden_records(ORG, NS, ids, memory_keys=long_keys, ch=client)
    assert hidden == set()
    bound = [params for _, params in client.sent]
    assert all(ch_params.fits(p["ids"]) and ch_params.fits(p["memory_keys"]) for p in bound)
    by_keys: dict[tuple[str, ...], list[str]] = {}
    for p in bound:
        by_keys.setdefault(tuple(p["memory_keys"]), []).extend(p["ids"])
    assert sorted(k for keys in by_keys for k in keys) == sorted(long_keys)
    assert len(by_keys) > 1 and all(sorted(asked) == sorted(ids) for asked in by_keys.values())


@_local
async def test_the_check_reads_two_statements_a_page_and_none_for_records_with_no_key(
    stored: tuple[KeptCH, list[LabelScope]], monkeypatch: pytest.MonkeyPatch
) -> None:
    """`record_query.hidden_records` under a scope that leaves out no row. A page of
    records with keys costs two statements: the records' writers, then those writers'
    rows. A page whose records hold no key costs none, and neither does an empty one. An
    id is answered as its caller spelled it. Fails when a page of records with no key
    pays for a check that can hide none of them, or when a spelling of a hidden id other
    than ClickHouse's keeps the record in the read."""
    kept, _ = stored
    await _four_records(kept)
    sent: list[str] = []
    query_all = kept.query_all

    async def recorded(sql: str, params: Any = None, **kw: Any) -> list[Any]:
        sent.append(sql)
        return await query_all(sql, params, **kw)

    monkeypatch.setattr(kept, "query_all", recorded)
    spelled = [_rid(4).upper(), _rid(4).replace("-", "")]
    page = {"schema_names": [SCHEMA], "memory_keys": [HIGH_KEY, PLAIN_KEY]}
    hidden = await record_query.hidden_records(ORG, NS, [*spelled, _rid(1)], **page)
    assert hidden == set(spelled)
    assert ["loom.memory_records" in sent[0], "loom.memory FINAL" in sent[1]] == [True, True]
    assert len(sent) == 2
    sent.clear()
    keyless = {"schema_names": [SCHEMA], "memory_keys": [""]}
    assert await record_query.hidden_records(ORG, NS, [_rid(2)], **keyless) == set()
    assert await record_query.hidden_records(ORG, NS, []) == set()
    assert sent == []


@pytest.mark.parametrize("narrowed", [False, True], ids=["plain scope", "narrowing scope"])
@pytest.mark.parametrize("read", ["heads_by_ids", "hidden_heads"])
async def test_under_postgres_a_record_read_tests_the_writers_rows_sensitivity_in_sql(
    monkeypatch: pytest.MonkeyPatch, read: str, narrowed: bool
) -> None:
    """Under Postgres, memory.record.query's hydration and the check of the heads no
    record read serves each send one statement that tests the sensitivity stored on the
    memory head of each head's writer at its key, under a scope that leaves out no row
    and beside the label test under one that does. The reads of a kind's heads, which the
    decision readers take, send no such test. Fails when a head whose writer's row is
    `high` is served by a record read, or when the test reaches a reader that serves a
    decision's record by its own rules."""
    statements: list[str] = []

    async def load(org: str, targets: tuple[str, ...] | None) -> LabelScope:
        unheld = {NS: (_REMOVAL,)} if narrowed else {}
        return LabelScope(targets=targets, unheld=unheld)

    async def fetch(sql: str, *args: Any) -> list[dict[str, Any]]:
        statements.append(sql)
        return []

    monkeypatch.setattr(label_scope, "_loader", load)
    monkeypatch.setattr(pg, "fetch", fetch)
    high = "m.row->>'sensitivity' = 'high'"
    await getattr(pg_records, read)(ORG, NS, [_rid(1)])
    (sql,) = statements
    assert pg_records._WRITER_HIGH in sql and high in pg_records._WRITER_HIGH
    label_test = pg_records._WRITER_HIDDEN.split("{admits}")[0]
    assert (label_test in sql) == narrowed
    # The hydration keeps the heads neither test holds of; the check answers the others.
    term = f"({label_test}" if narrowed else pg_records._WRITER_HIGH
    assert (f"AND NOT {term}" in sql, f"AND {term}" in sql) == (
        (True, False) if read == "heads_by_ids" else (False, True)
    )
    statements.clear()
    await pg_records.kind_heads(ORG, NS, SCHEMA, ["k"], tag="t")
    await pg_records.writer_records(ORG, NS, SCHEMA, [("k", "agent-a", "-", "-")])
    await pg_records.heads_of_pairs(ORG, NS, SCHEMA, [("k", _rid(1))])
    assert len(statements) == 3 and not any(high in sql for sql in statements)


async def test_under_postgres_a_record_with_no_head_is_judged_by_its_writers_row(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`record_query.hidden_records` under Postgres over three records ClickHouse holds: a
    head Postgres answers as hidden, a superseded record whose writer's memory head is
    `high` in the authority, and a superseded record whose writer's head is not. The
    first two are answered. Fails when a record with no head, which only ClickHouse
    holds, is served by a history or quoted by a conflict while its writer's row is
    `high`."""
    head, closed, plain = _rid(1), _rid(2), _rid(3)
    writers = {head: "agent-a", closed: "agent-b", plain: "agent-c"}
    asked: list[Any] = []

    class _Writers:
        async def query_all(self, sql: str, params: Any = None, **_: Any) -> list[dict[str, Any]]:
            assert "FROM loom.memory_records FINAL" in sql
            return [
                _memory(HIGH_KEY, 1, agent=agent) | {"rid": rid, "by_label": rid == head}
                for rid, agent in writers.items()
            ]

    async def hidden_heads(org: str, namespace: str, ids: Any) -> set[str]:
        return {head}

    async def label_heads(keys: Any, *, include_tombstoned: bool = False) -> dict[Any, Any]:
        asked.append((sorted(k[2] for k in keys), include_tombstoned))
        levels = {"agent-a": "", "agent-b": "high", "agent-c": "medium"}
        return {k: _memory(HIGH_KEY, 1, levels[k[2]], agent=k[2]) for k in keys}

    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(pg_records, "hidden_heads", hidden_heads)
    monkeypatch.setattr(pg_memory, "label_heads_by_identity_keys", label_heads)
    client: Any = _Writers()
    hidden = await record_query.hidden_records(ORG, NS, [head, closed, plain], ch=client)
    assert hidden == {head, closed}
    assert asked == [(["agent-a", "agent-b", "agent-c"], True)]

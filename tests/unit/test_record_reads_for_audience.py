"""`memory.record.query` and `memory.record.history` for an audience that narrows the read
(real SQL on clickhouse-local): each serves the records written for no one user that the
request's label scope, what both the caller and the audience read, admits, and counts
under `withheld.label` the records, or versions, of the label sets the caller reads and
the audience does not, among those the page would have held. A record written for one
user is served to no audience and counted nowhere, so the leg reads partly searched; so
does a read whose count failed or that no count can judge. A record of a memory whose
row is `high` in any version is out of the count as it is out of the read. A query at a
time refuses an audience.

Namespace `plans` holds record `a`, and its derived shadow record `b`, labelled with set 7
(a namespace `r`). A scope that reads set 7 serves both; one that withholds it for the
audience serves `a` and counts `b`; one whose caller does not read it serves `a` and
counts nothing.

While an erasure fences a record's writer, its history for an audience answers as that
of a record never written: no version served and none counted.

A defect these fail on: a record of one user served to an audience or dropped with the
answer still complete, a withheld record served, left uncounted or counted though the
caller does not read its label, one counted though it falls past a full page, a version
of a withheld record served in its history, a count that failed reading as complete, a
past-time query served to an audience, or the history of a fenced record served or
counted."""

from __future__ import annotations

import json
import uuid
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from server.auth import reach
from server.core import label_scope, pg
from server.core.errors import AuthInsufficientError
from server.core.label_scope import LabelScope
from server.core.naming import shadow_of
from server.knowledge.app import coverage_tally
from server.memory.api.models_records import MemoryRecordHistoryInput, MemoryRecordQueryInput
from server.memory.app import past_time, records
from server.memory.store import record_query
from tests.unit import clickhouse_local

pytestmark = pytest.mark.skipif(
    clickhouse_local.CLICKHOUSE is None, reason="needs the clickhouse binary"
)

ORG, NS, SCHEMA = "acme", "plans", "plan_owner"
SHADOW = shadow_of(NS)
SET = 7
# Set 7 read by the request, withheld from it by its audience, and read by neither.
READS, WITHHELD, NEITHER = (
    LabelScope(targets=(NS,), shadows={SHADOW: (SET,)}),
    LabelScope(targets=(NS,), withhold={SHADOW: (SET,)}),
    LabelScope(targets=(NS,)),
)


# The fence the erasure ledger answers each read with: none until a test sets one.
FENCE = [past_time.Fence()]


@pytest.fixture
def ch(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> clickhouse_local.KeptCH:
    """The record tables, the history its view fills, the memory rows with the history of
    their versions, which a record read judges a record's writer by, the client every read
    takes, and an erasure ledger that answers `FENCE[0]`."""

    async def fence(*_: Any) -> past_time.Fence:
        return FENCE[0]

    FENCE[0] = past_time.Fence()
    monkeypatch.setattr(past_time, "_fence", fence)
    local = clickhouse_local.KeptCH(
        tmp_path,
        clickhouse_local.ddl("memory"),
        clickhouse_local.ddl("memory_versions"),
        clickhouse_local.view("memory_versions_mv"),
        clickhouse_local.ddl("memory_records"),
        clickhouse_local.ddl("memory_record_fields"),
        clickhouse_local.ddl("memory_record_versions"),
        clickhouse_local.view("memory_record_versions_mv"),
    )
    monkeypatch.setattr(pg, "enabled", lambda: False)
    monkeypatch.setattr("server.core.ch.get_client", lambda: local)
    monkeypatch.setattr(records, "get_client", lambda: local)
    return local


def _loader(scope: LabelScope) -> Any:
    """A loader answering `scope`, which notes the shadows whose rows its audience withheld
    on the open count, as the platform's loader does (`namespace_labels._note_taken`)."""

    async def load(org: str, targets: tuple[str, ...] | None) -> LabelScope:
        if scope.withhold:
            reach.note_label_withheld(frozenset(scope.withhold))
        return scope

    return load


@pytest.fixture
def scoped(monkeypatch: pytest.MonkeyPatch) -> Any:
    def under(scope: LabelScope) -> None:
        monkeypatch.setattr(label_scope, "_loader", _loader(scope))

    return under


async def _record(
    ch: clickhouse_local.KeptCH, key: str, at: str, *, namespace: str = NS, **over: Any
) -> str:
    rid = str(uuid.uuid4())
    row = {
        "record_id": rid,
        "org": ORG,
        "namespace": namespace,
        "schema_id": str(uuid.uuid4()),
        "schema_name": SCHEMA,
        "memory_key": key,
        "record_json": json.dumps({"owner": key}),
        "updated_at": at,
        **over,
    }
    await ch.insert("loom.memory_records", [row])
    return rid


@pytest.fixture
async def held(ch: clickhouse_local.KeptCH) -> dict[str, str]:
    """`a` in the namespace and `b`, newer, in its shadow under set 7, each by its key."""
    return {
        "a": await _record(ch, "a", "2026-03-01 10:00:00"),
        "b": await _record(ch, "b", "2026-03-01 11:00:00", namespace=SHADOW, label_set_id=SET),
    }


@pytest.fixture
def audience() -> Iterator[None]:
    group = reach.Audience("group", name="g", sent="group:g")
    with reach.bound(reach.Reach(org=ORG, audience=group)):
        yield


def _query(**over: Any) -> MemoryRecordQueryInput:
    return MemoryRecordQueryInput(org=ORG, namespace=NS, schema_name=SCHEMA, **over)


def _legs(out: Any) -> list[tuple[str, str, str | None, int | None]]:
    return [(leg.leg, leg.state, leg.reason, leg.hits) for leg in out.coverage.legs]


@pytest.mark.usefixtures("held", "audience")
@pytest.mark.parametrize(
    "scope, served, withheld",
    [(READS, {"a", "b"}, {}), (WITHHELD, {"a"}, {"label": 1}), (NEITHER, {"a"}, {})],
    ids=["audience-reads-the-label", "audience-withholds-it", "caller-does-not-read-it"],
)
async def test_a_query_serves_what_the_audience_reads_and_counts_what_it_withheld(
    scoped: Any, scope: LabelScope, served: set[str], withheld: dict[str, int]
) -> None:
    scoped(scope)
    out = await records.handle_memory_record_query(_query())
    assert {row.memory_key for row in out.rows} == served
    assert out.coverage is not None
    assert out.coverage.withheld == withheld
    assert _legs(out) == [("memory", "searched", None, len(served))]
    assert out.coverage.complete == (not withheld)


@pytest.mark.usefixtures("audience")
@pytest.mark.parametrize("b_at, counted", [("11:00:00", 1), ("09:00:00", 0)])
async def test_a_full_page_counts_only_what_it_would_have_held(
    ch: clickhouse_local.KeptCH, scoped: Any, b_at: str, counted: int
) -> None:
    """A page of one serves `a`: `b`, withheld, is counted when it is newer than `a`, so
    the caller's own page would have held it, and not when it is older."""
    await _record(ch, "a", "2026-03-01 10:00:00")
    await _record(ch, "b", f"2026-03-01 {b_at}", namespace=SHADOW, label_set_id=SET)
    scoped(WITHHELD)
    out = await records.handle_memory_record_query(_query(limit=1))
    assert [row.memory_key for row in out.rows] == ["a"]
    assert out.coverage is not None
    assert out.coverage.withheld == ({"label": counted} if counted else {})
    assert out.coverage.complete == (not counted)


@pytest.mark.usefixtures("audience")
async def test_a_record_of_one_user_is_served_to_no_audience_and_marks_the_leg(
    ch: clickhouse_local.KeptCH, held: dict[str, str], scoped: Any
) -> None:
    await _record(ch, "u", "2026-03-01 12:00:00", user_id="alice")
    scoped(READS)
    out = await records.handle_memory_record_query(_query())
    assert {row.memory_key for row in out.rows} == {"a", "b"}
    assert out.coverage is not None and out.coverage.withheld == {}
    assert _legs(out) == [("memory", "partial", "audience", 2)]
    assert not out.coverage.complete


@pytest.fixture
async def high(ch: clickhouse_local.KeptCH, held: dict[str, str]) -> str:
    """Beside `a` and `b`, the id of a record written for the user alice at a key where
    its writer's memory row was `high` in an earlier version."""
    writer = {"user_id": "alice", "session_id": "-"}
    row = {"org": ORG, "namespace": NS, "agent": "agent-a", "memory_key": "u", **writer}
    row |= {"memory_id": str(uuid.uuid4()), "value": '"a fact"'}
    versions = [{**row, "version": 1, "sensitivity": "high"}, {**row, "version": 2}]
    await ch.insert("loom.memory", versions)
    return await _record(ch, "u", "2026-03-01 12:00:00", identity_agent="agent-a", **writer)


@pytest.mark.usefixtures("audience", "high")
async def test_a_query_for_an_audience_counts_no_record_of_a_high_memory(scoped: Any) -> None:
    """memory.record.query for an audience over `a`, `b` and a record of one user whose
    writer's memory row was `high` in an earlier version. The answer serves `a` and `b`
    and reads complete, with the leg searched: the count beside the page leaves the
    record out as the page does. Fails when the coverage of a read for an audience
    counts the record."""
    scoped(READS)
    out = await records.handle_memory_record_query(_query())
    assert {row.memory_key for row in out.rows} == {"a", "b"}
    assert out.coverage is not None and out.coverage.withheld == {}
    assert _legs(out) == [("memory", "searched", None, 2)]
    assert out.coverage.complete


@pytest.mark.usefixtures("audience")
async def test_a_history_for_an_audience_counts_no_version_of_a_record_of_a_high_memory(
    high: str, scoped: Any
) -> None:
    """memory.record.history for an audience of a record of one user whose writer's
    memory row was `high` in an earlier version, and of an id that names no record. Both
    answer the same: no version, nothing withheld and the leg searched. Fails when the
    coverage of the two histories differs."""
    scoped(READS)
    answers = []
    for record_id in (high, str(uuid.uuid4())):
        ask = MemoryRecordHistoryInput(org=ORG, namespace=NS, record_id=record_id)
        out = await records.handle_memory_record_history(ask)
        assert out.rows == [] and out.coverage is not None
        answers.append((out.coverage.withheld, _legs(out), out.coverage.complete))
    assert answers[0] == answers[1] == ({}, [("memory", "searched", None, 0)], True)


async def test_the_caller_alone_reads_every_record_it_reads(
    ch: clickhouse_local.KeptCH, held: dict[str, str], scoped: Any
) -> None:
    await _record(ch, "u", "2026-03-01 12:00:00", user_id="alice")
    scoped(READS)
    out = await records.handle_memory_record_query(_query())
    assert {row.memory_key for row in out.rows} == {"a", "b", "u"}
    assert out.coverage is not None and out.coverage.complete


@pytest.mark.usefixtures("held", "audience")
async def test_a_count_that_fails_leaves_the_page_served_and_the_leg_partial(
    scoped: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def fails(*_: Any, **__: Any) -> list[dict[str, Any]]:
        raise RuntimeError("count failed")

    monkeypatch.setattr(record_query, "audience_cost", fails)
    scoped(WITHHELD)
    out = await records.handle_memory_record_query(_query())
    assert [row.memory_key for row in out.rows] == ["a"]
    assert out.coverage is not None and out.coverage.withheld == {}
    assert _legs(out) == [("memory", "partial", "audience", 1)]


async def test_a_scope_that_leaves_out_rows_by_their_removals_sends_no_count() -> None:
    """Such a scope also judges a record by its writer's memory row, which no count reads:
    the read is served and the tally marked, with no count sent."""
    sent: list[str] = []

    async def read() -> list[str]:
        return ["page"]

    async def cost() -> list[dict[str, Any]]:
        sent.append("cost")
        return []

    narrows = LabelScope(targets=(NS,), unheld={NS: ("r#0:everyone",)})
    with coverage_tally.collect() as tally:
        page, counted = await records._beside_audience_cost(narrows, read(), cost, "test")
    assert (page, counted, sent) == (["page"], None, [])
    assert tally.audience_uncounted


@pytest.mark.usefixtures("held", "audience")
async def test_a_query_at_a_time_refuses_an_audience(scoped: Any) -> None:
    scoped(READS)
    at = datetime(2026, 3, 2, tzinfo=UTC)
    with pytest.raises(AuthInsufficientError) as refused:
        await records.handle_memory_record_query(_query(known_as_of=at))
    assert refused.value.extra["reason"] == "audience_unsupported"


@pytest.mark.usefixtures("audience")
async def test_a_history_serves_no_version_the_audience_cannot_read_and_counts_it(
    ch: clickhouse_local.KeptCH, held: dict[str, str], scoped: Any
) -> None:
    async def history(key: str) -> Any:
        ask = MemoryRecordHistoryInput(org=ORG, namespace=NS, record_id=held[key])
        return await records.handle_memory_record_history(ask)

    scoped(READS)
    assert [row.memory_key for row in (await history("b")).rows] == ["b"]
    scoped(WITHHELD)
    out = await history("b")
    assert out.rows == []
    assert out.coverage is not None and out.coverage.withheld == {"label": 1}
    out = await history("a")
    assert [row.memory_key for row in out.rows] == ["a"]
    assert out.coverage is not None and out.coverage.complete
    held["u"] = await _record(ch, "u", "2026-03-01 12:00:00", user_id="alice")
    out = await history("u")
    assert out.rows == []
    assert out.coverage is not None and out.coverage.withheld == {}
    assert _legs(out) == [("memory", "partial", "audience", 0)]


@pytest.mark.usefixtures("audience")
@pytest.mark.parametrize(
    "fence", [past_time.Fence(users=frozenset({"alice"})), past_time.Fence(whole=True)]
)
async def test_the_history_of_a_fenced_record_answers_as_one_never_written(
    ch: clickhouse_local.KeptCH, held: dict[str, str], scoped: Any, fence: past_time.Fence
) -> None:
    """Under a scope that withholds set 7 from the audience, a fence that holds alice
    leaves the history of her record, partly searched with no fence, as that of a record
    never written: no version served or counted, and complete. Under alice's user fence
    `b`, withheld and counted with no fence, is still counted; under a fence over the
    whole namespace it too answers as one never written. Fails when the history reads no
    erasure ledger, drops the versions and counts them, or counts no version under any
    fence."""

    async def history(record_id: str) -> Any:
        ask = MemoryRecordHistoryInput(org=ORG, namespace=NS, record_id=record_id)
        return await records.handle_memory_record_history(ask)

    scoped(WITHHELD)
    alices = await _record(ch, "u", "2026-03-01 12:00:00", user_id="alice")
    never = await history(str(uuid.uuid4()))
    assert never.rows == [] and never.coverage is not None and never.coverage.complete
    assert (await history(held["b"])).coverage.withheld == {"label": 1}
    FENCE[0] = fence
    assert await history(alices) == never
    if fence.whole:
        assert await history(held["b"]) == never
    else:
        assert (await history(held["b"])).coverage.withheld == {"label": 1}

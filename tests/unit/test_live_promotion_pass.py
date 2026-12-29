"""The `live_promotion` pass: each statement shape a live source's proven queries ran often
enough, by enough people, becomes one private draft, written once, unless the source's
approved spec already holds its operation; the shapes with an operation or a draft are left
out of the count by name, so they never take a new shape's place; nothing is proposed until
every live process runs the proven-query migration, and one live source that fails leaves
the next."""

from __future__ import annotations

import json
from collections.abc import AsyncIterator, Iterator, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from typing import Any

import pytest

from server.core import leases
from server.identity.domain.read_scope import WHOLE_NAMESPACE
from server.live.app import proven
from server.live.domain import spec
from server.live.domain.model import SourceRow, Spec
from server.live.domain.proven import (
    PROVEN_QUERY_MIGRATION,
    ProvenParam,
    ProvenValue,
    operation_id,
    proposed_operation,
    run_tag,
)
from server.live.domain.spec import LiveOperationIn
from server.live.store import proven as store
from server.live.store.proven import ShapeCount
from server.live.workers import promotion
from server.memory.app import definition_drafts
from server.memory.domain.definitions import LIVE_OPERATION_DRAFT_KIND
from server.memory.domain.delete_marks import PROVEN_TRACE
from server.memory.domain.memory_types import PROVEN_QUERY
from server.memory.domain.trust import ACTOR_SUBJECT
from server.settings import settings
from server.workers import pass_context
from tests.unit.clickhouse_local import CLICKHOUSE, LocalCH, ddl
from tests.unit.test_live_sources import Store

SHAPE = "0a1b2c3d4e5f"


def _row(name: str = "events", **changes: Any) -> SourceRow:
    return SourceRow.of(
        Store().seed(
            source_name=name,
            source_id=f"src-{name}",
            active_spec="d" * 64,
            check_state="ready",
            **changes,
        )
    )


def example(source_id: str = "src-events", **changes: Any) -> ProvenValue:
    return ProvenValue(
        **{
            "statement": "SELECT service, count() AS n FROM db.events "
            "WHERE service = {p1:String} GROUP BY service",
            "params": [ProvenParam(name="p1", type="String")],
            "example": {"p1": "checkout"},
            "statement_digest": "a" * 64,
            "shape": SHAPE + "b" * 52,
            "tables": ["db.events"],
            "registration": "team/events",
            "source_id": source_id,
            "columns": [("service", "String"), ("n", "UInt64")],
            "run": run_tag("run-1"),
        }
        | changes
    )


@dataclass
class World:
    rows: list[SourceRow] = field(default_factory=lambda: [_row()])
    shapes: dict[str, list[ShapeCount]] = field(
        default_factory=lambda: {"events": [ShapeCount(SHAPE, runs=12, principals=4)]}
    )
    active: dict[str, Spec] = field(default_factory=dict)
    failing: set[str] = field(default_factory=set)
    examples: dict[str, ProvenValue | None] = field(default_factory=dict)
    drafts: dict[str, dict[str, Any]] = field(default_factory=dict)
    fleet: bool = True
    afters: list[Any] = field(default_factory=list)
    asked: list[dict[str, Any]] = field(default_factory=list)
    tags: list[str] = field(default_factory=list)
    counted: list[str] = field(default_factory=list)
    # The read scope of each read of the newest records, and the limit of each read of
    # the drafted shapes.
    scopes: list[Any] = field(default_factory=list)
    claim_limits: list[int] = field(default_factory=list)


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> Iterator[World]:
    w = World()

    async def nothing_refused() -> list[str]:
        return []

    async def fleet_at(ch: Any, migration: int) -> bool:
        assert migration == PROVEN_QUERY_MIGRATION
        return w.fleet

    async def ready_rows(*, after: Any, limit: int) -> list[SourceRow]:
        w.afters.append(after)
        return [r for r in w.rows if after is None or r.key > after][:limit]

    async def shapes_past(
        org: str, ns: str, name: str, source_id: str, **kw: Any
    ) -> list[ShapeCount]:
        assert source_id == f"src-{name}"
        w.asked.append(kw)
        if name in w.failing:
            raise RuntimeError("the store failed")
        return [s for s in w.shapes.get(name, []) if s.shape12 not in kw["skip"]]

    async def read(org: str, ns: str, name: str, digest: str) -> Spec | None:
        return w.active.get(name)

    async def newest(
        row: SourceRow, shapes: Any, *, scope: Any = None
    ) -> dict[str, tuple[Any, ProvenValue]]:
        w.scopes.append(scope)
        found = w.examples.get(row.source_name, example(row.source_id))
        return {s: (None, found) for s in shapes} if found is not None else {}

    async def find(org: str, ns: str, cid: str) -> dict[str, Any] | None:
        return w.drafts.get(cid)

    async def resource_ids(org: str, ns: str, kind: str, prefix: str, *, limit: int) -> list[str]:
        assert kind == LIVE_OPERATION_DRAFT_KIND
        w.claim_limits.append(limit)
        resources = [str(d["source_resource_id"]) for d in w.drafts.values()]
        return [r for r in resources if r.startswith(prefix)][:limit]

    async def persist(row: dict[str, Any], **_: Any) -> None:
        w.drafts[row["candidate_id"]] = row

    @asynccontextmanager
    async def holding(name: str, **_: Any) -> AsyncIterator[bool]:
        yield True

    monkeypatch.setattr(promotion.org_registry, "work_refused", nothing_refused)
    monkeypatch.setattr(promotion.org_registry, "takes_work", lambda org, refused: True)
    monkeypatch.setattr(promotion.machines, "fleet_at", fleet_at)
    monkeypatch.setattr(promotion, "get_client", object)
    monkeypatch.setattr(promotion.registrations, "ready_rows", ready_rows)
    monkeypatch.setattr(promotion.store, "shapes_past", shapes_past)
    monkeypatch.setattr(promotion.specs, "read", read)
    monkeypatch.setattr(proven, "newest_examples", newest)
    monkeypatch.setattr(promotion, "set_query_tag", w.tags.append)
    monkeypatch.setattr(
        promotion.metrics, "record_live_proven", lambda *, result, n=1: w.counted.append(result)
    )
    monkeypatch.setattr(definition_drafts.pg, "enabled", lambda: False)
    monkeypatch.setattr(definition_drafts.learnings, "find_candidate", find)
    monkeypatch.setattr(definition_drafts.learnings, "resource_ids", resource_ids)
    monkeypatch.setattr(definition_drafts.definition_queue, "persist", persist)
    monkeypatch.setattr(leases, "holding", holding)
    yield w
    pass_context.clear()


async def _pass(cursor: str = "") -> tuple[dict[str, int], pass_context.PassContext]:
    ctx = pass_context.begin(promotion.WORKER, resume_cursor=cursor)
    return await promotion.run_pass(), ctx


def _cid(row: SourceRow, shape12: str = SHAPE) -> str:
    return definition_drafts.candidate_id(
        row.org, row.namespace, LIVE_OPERATION_DRAFT_KIND, f"{row.source_id}/{shape12}"
    )


async def test_a_shape_at_the_thresholds_is_proposed_once(world: World) -> None:
    done, _ = await _pass()
    assert done == {"sources": 1, "proposed": 1}
    row = world.rows[0]
    draft = world.drafts[_cid(row)]
    assert draft["source_resource_id"] == f"src-events/{SHAPE}"
    assert draft["supporter_count"] == 4
    assert draft["rationale"] == "Run 12 times by 4 people in 14 days."
    value = json.loads(draft["proposed_value"])
    assert value["registration"] == "team/events" and value["source_id"] == "src-events"
    assert value["operation"]["id"] == operation_id(SHAPE)
    assert (value["runs"], value["principals"], value["window_days"]) == (12, 4, 14)
    assert world.counted == ["proposed"]
    # Its records are read for the whole namespace: the pass reads for no request.
    assert world.scopes == [WHOLE_NAMESPACE]
    # The next pass leaves the drafted shape out of its count, and proposes nothing.
    done, _ = await _pass()
    assert done == {"sources": 1, "proposed": 0} and len(world.drafts) == 1
    assert [asked["skip"] for asked in world.asked] == [[], [SHAPE]]
    assert world.counted == ["proposed"]
    assert world.claim_limits == [promotion.SKIP_MAX] * 2


async def test_a_drafted_shape_never_takes_a_new_ones_place(world: World) -> None:
    """Fails when the shapes with a draft, decided or not, or with an operation are counted:
    past `SHAPES_MAX` of them the source would never propose a new shape again."""
    known = [f"{n:012x}" for n in range(store.SHAPES_MAX)]
    row = world.rows[0]
    for shape12 in known[1:]:
        world.drafts[_cid(row, shape12)] = {"source_resource_id": f"{row.source_id}/{shape12}"}
    # Another source's draft of the same shape leaves this one's count alone.
    world.drafts["other"] = {"source_resource_id": f"src-other/{SHAPE}"}
    op = proposed_operation(example(), known[0], runs=12, principals=4)
    approved = spec.operation_of(LiveOperationIn.model_validate({**op, "golden_params": {}}))
    world.active["events"] = Spec(
        digest="d" * 64, namespace="team", source_name="events", operations={op["id"]: approved}
    )
    world.shapes["events"] = [ShapeCount(s, runs=50, principals=9) for s in known] + [
        ShapeCount(SHAPE, runs=12, principals=4)
    ]
    done, _ = await _pass()
    assert world.asked[0]["skip"] == sorted(known)
    assert done["proposed"] == 1 and _cid(row) in world.drafts


async def test_a_draft_another_pass_wrote_first_is_not_counted(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a pass that lost the draft's insert to an overlapping one counts it as
    proposed."""

    async def lost(row: dict[str, Any]) -> bool:
        return False

    monkeypatch.setattr(definition_drafts.pg, "enabled", lambda: True)
    monkeypatch.setattr(definition_drafts.definition_queue, "insert_first", lost)
    done, _ = await _pass()
    assert done["proposed"] == 0 and world.counted == []


async def test_a_shape_whose_operation_is_approved_is_not_proposed(world: World) -> None:
    op = proposed_operation(example(), SHAPE, runs=12, principals=4)
    approved = spec.operation_of(LiveOperationIn.model_validate({**op, "golden_params": {}}))
    world.active["events"] = Spec(
        digest="d" * 64, namespace="team", source_name="events", operations={op["id"]: approved}
    )
    done, _ = await _pass()
    assert done["proposed"] == 0 and world.drafts == {}


async def test_a_shape_whose_records_all_left_is_not_proposed(world: World) -> None:
    world.examples["events"] = None
    assert (await _pass())[0]["proposed"] == 0
    assert world.drafts == {}


async def test_a_shape_no_spec_takes_is_counted_and_logged_once(
    world: World, caplog: pytest.LogCaptureFixture
) -> None:
    """Fails when a shape whose operation no spec takes is counted, logged and read again on
    every pass: it would tick `unproposable` once a pass and, with more runs, keep the
    places of new shapes among the `SHAPES_MAX` counted."""
    world.examples["events"] = example(columns=[])
    caplog.set_level("WARNING", logger=promotion.log.name)
    assert (await _pass())[0]["proposed"] == 0
    row = world.rows[0]
    recorded = world.drafts[_cid(row)]
    assert (recorded["status"], recorded["proposed_value"]) == ("rejected", "")
    assert world.counted == ["unproposable"]
    assert [r.getMessage() for r in caplog.records] == [
        f"proven query shape not proposed: registration=team/events shape={SHAPE} (too_short)"
    ]
    # The next pass leaves the shape out of its count: no tick, no line.
    assert (await _pass())[0]["proposed"] == 0
    assert world.asked[-1]["skip"] == [SHAPE]
    assert world.counted == ["unproposable"] and len(caplog.records) == 1


async def test_below_the_fleet_the_pass_reads_no_live_source(world: World) -> None:
    world.fleet = False
    done, ctx = await _pass()
    assert done == {"sources": 0, "proposed": 0}
    assert world.afters == [] and ctx.idle and world.drafts == {}


async def test_one_live_source_failing_leaves_the_next(world: World) -> None:
    world.rows = [_row("alpha"), _row("events")]
    world.failing = {"alpha"}
    done, ctx = await _pass()
    assert done == {"sources": 1, "proposed": 1}
    assert [what for what, _, _ in ctx.failures] == ["live operation proposal"]
    assert list(world.drafts) == [_cid(world.rows[1])]


async def test_the_pass_tags_its_statements(world: World) -> None:
    await _pass()
    assert world.tags == ["worker.live_promotion"]


async def test_the_pass_resumes_after_its_cursor_and_starts_over_at_the_end(
    world: World,
) -> None:
    world.rows = [_row("alpha"), _row("events")]
    _, ctx = await _pass(json.dumps(list(world.rows[0].key)))
    assert world.afters == [world.rows[0].key]
    assert list(world.drafts) == [_cid(world.rows[1])]
    # The page was not full: the next pass starts from the first live source.
    assert ctx.cursor == ""
    for cursor in ("", "not json", json.dumps(["acme", "team"])):
        await _pass(cursor)
    assert world.afters[1:] == [None, None, None]


async def test_a_full_page_leaves_its_last_live_source_as_the_cursor(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    world.rows = [_row("alpha"), _row("events")]
    monkeypatch.setattr(promotion, "PROMOTION_ROWS_PER_PASS", 1)
    _, ctx = await _pass()
    assert json.loads(ctx.cursor) == list(world.rows[0].key)


async def test_a_source_of_another_engine_is_not_read(world: World) -> None:
    world.rows = [_row(engine="promql")]
    assert (await _pass())[0] == {"sources": 0, "proposed": 0}
    assert world.asked == []


async def test_the_thresholds_are_read_on_each_pass(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _pass()
    monkeypatch.setattr(settings, "live_promotion_min_runs", 3)
    monkeypatch.setattr(settings, "live_promotion_window_days", 30)
    await _pass()
    assert [{k: v for k, v in asked.items() if k != "skip"} for asked in world.asked] == [
        {"min_runs": 10, "min_principals": 3, "days": 14},
        {"min_runs": 3, "min_principals": 3, "days": 30},
    ]


def test_the_worker_runs_only_under_its_switch(monkeypatch: pytest.MonkeyPatch) -> None:
    """Off, the supervisor starts no pass, so no shape is proposed."""
    from server.workers import registry

    [row] = [w for w in registry._WORKERS if w.name == promotion.WORKER]
    assert (row.module, row.enabled, row.interval) == (
        "server.live.workers.promotion",
        "live_promotion_enabled",
        3600,
    )
    monkeypatch.setattr(settings, "live_promotion_enabled", False)
    assert promotion.WORKER not in registry.enabled_worker_names()
    monkeypatch.setattr(settings, "live_promotion_enabled", True)
    assert promotion.WORKER in registry.enabled_worker_names()


class _Recording:
    def __init__(self, rows: list[dict[str, Any]]) -> None:
        self.rows = rows
        self.sent: list[tuple[str, dict[str, Any]]] = []

    async def query_all(self, sql: str, params: dict[str, Any], **_: Any) -> list[dict[str, Any]]:
        self.sent.append((sql, params))
        return self.rows


async def test_shapes_are_counted_by_the_people_whose_answers_kept_their_records() -> None:
    """Fails when a record counts for the writer of its newest version, which a pin or a
    revision that keeps the text writes under another person's name, when the read of the
    history is not held to the source's records in the window, or when a record with no
    history is not counted."""
    ch = _Recording([{"shape12": SHAPE, "runs": 12, "principals": 4}])
    found = await store.shapes_past(
        "acme",
        "team",
        "events",
        "src-events",
        min_runs=10,
        min_principals=3,
        days=14,
        skip=["f" * 12],
        ch=ch,
    )
    assert found == [ShapeCount(SHAPE, 12, 4)]
    sql, params = ch.sent[0]
    assert sql.count("LEFT JOIN") == 1
    heads, history = sql.split("LEFT JOIN")
    history, after = history.split("GROUP BY shape12")
    # A record counts for the person its earliest version under the live plane's trace
    # names, as a user erasure names a writer, and with no such version in the history,
    # for the person its newest version names.
    assert f"argMin({ACTOR_SUBJECT}, version) AS subject, count() AS versions" in history
    assert "FROM loom.memory_versions\n" in history
    assert "GROUP BY memory_key\n) AS kept USING (memory_key)" in history
    assert f"SELECT memory_key, {ACTOR_SUBJECT} AS subject" in heads
    assert "uniqExact(if(kept.versions > 0, kept.subject, head.subject)) AS principals" in heads
    assert "count() AS runs" in heads
    assert "FROM loom.memory FINAL" in heads
    # Each read takes the source's key range, the live plane's versions and the window,
    # less the shapes left out, which are filtered before the groups are cut to the most
    # runs.
    for read in (heads, history):
        assert "org = {org:String} AND namespace = {ns:String}" in read
        assert "agent = '-' AND user_id = '-' AND session_id = '-'" in read
        assert "AND startsWith(memory_key, {prefix:String})" in read
        assert "AND memory_type = {type:String}" in read
        assert "AND startsWith(source_trace, {trace:String})" in read
        assert "AND created_at >= now() - toIntervalDay({days:UInt16})" in read
        assert "AND splitByChar(':', memory_key)[3] NOT IN {skip:Array(String)}" in read
    # A live source of the same name that was removed leaves its records out, and so does
    # a record that was deleted or retired.
    assert "JSONExtractString(value, 'source_id') = {source_id:String}" in heads
    assert "AND tombstoned_at IS NULL AND status = 'active'" in heads
    assert "HAVING runs >= {min_runs:UInt32} AND principals >= {min_principals:UInt32}" in after
    # A shape none of whose records a spec may copy is not counted: no approval could take
    # golden parameters from it, and it would keep a new shape's place.
    assert (
        "(sensitivity != 'high' AND label_set_id = 0 AND empty(reach_removed)) AS copyable" in heads
    )
    assert "AND countIf(copyable) > 0" in after
    assert f"LIMIT {store.SHAPES_MAX}\n" in after
    # A record with no version in the history reads zero versions under any session
    # default, and counts for its newest version's writer.
    assert after.rstrip().endswith("SETTINGS join_use_nulls = 0")
    assert params == {
        "org": "acme",
        "ns": "team",
        "prefix": "proven_query:events:",
        "type": PROVEN_QUERY,
        "trace": PROVEN_TRACE,
        "source_id": "src-events",
        "days": 14,
        "skip": ["f" * 12],
        "min_runs": 10,
        "min_principals": 3,
    }


ANA, BEN, CY, DEE = (f"human:{name}@example.com" for name in ("ana", "ben", "cy", "dee"))
# Nine more shapes, counted after `SHAPE` at equal runs.
PINNED, LOST, CASED, ERASED = "1b2c3d4e5f6a", "2c3d4e5f6a7b", "3d4e5f6a7b8c", "4e5f6a7b8c9d"
GRADED, FOLDED, MIXED = "5f6a7b8c9d0e", "6a7b8c9d0e1f", "7b8c9d0e1f2a"
LABELLED, ONCE = "8c9d0e1f2a3b", "9d0e1f2a3b4c"
_COLUMNS = (
    "org, namespace, agent, user_id, session_id, memory_key, memory_type, value, version, "
    "actor, source_trace"
)
# The columns of a head that the count leaves out, or whose record no spec may copy.
_HEAD_COLUMNS = (
    f"{_COLUMNS}, tombstoned_at, status, created_at, sensitivity, label_set_id, reach_removed"
)


def _version(
    shape12: str,
    run: int,
    version: int,
    actor: str,
    *,
    trace: str | None = None,
    source_id: str = "src-events",
    org: str = "acme",
    namespace: str = "team",
    agent: str = "-",
    user_id: str = "-",
    session_id: str = "-",
    name: str = "events",
    memory_type: str = "proven_query",
) -> tuple[str, ...]:
    """The values of `_COLUMNS`: a version that `actor` wrote of the record the answer
    `run` kept of the shape `shape12`, under the live plane's trace, as the version the
    answer kept, a pin that restates the record and a revision that keeps its text carry
    it. `trace` is another trace the version carries, and `source_id` another live source
    its value names; `org`, `namespace`, `agent`, `user_id`, `session_id` and
    `memory_type` place a row of the same key outside what the pass counts, and `name`
    keys it under another live source's name."""
    tag = f"{run:012x}"
    value = json.dumps({"source_id": source_id})
    carried = f"live.proven:{tag}" if trace is None else trace
    return (
        f"'{org}'",
        f"'{namespace}'",
        f"'{agent}'",
        f"'{user_id}'",
        f"'{session_id}'",
        f"'proven_query:{name}:{shape12}:{tag}'",
        f"'{memory_type}'",
        f"'{value}'",
        str(version),
        f"'{actor}'",
        f"'{carried}'",
    )


def _head(
    shape12: str,
    run: int,
    actor: str,
    *,
    tombstoned: bool = False,
    status: str = "active",
    age_days: int = 0,
    sensitivity: str = "",
    label_set_id: int = 0,
    reach_removed: str = "",
) -> tuple[str, ...]:
    """The values of `_HEAD_COLUMNS`: the record `_version` writes at version 10,
    deleted, in another status, created `age_days` ago, classed `sensitivity`, under the
    label set `label_set_id` or with the removal `reach_removed`."""
    return (
        *_version(shape12, run, 10, actor),
        "now()" if tombstoned else "NULL",
        f"'{status}'",
        f"now() - toIntervalDay({age_days})",
        f"'{sensitivity}'",
        str(label_set_id),
        f"['{reach_removed}']" if reach_removed else "[]",
    )


def _stored(table: str, *rows: tuple[str, ...], columns: str = _COLUMNS) -> str:
    values = ", ".join(f"({', '.join(row)})" for row in rows)
    return f"INSERT INTO loom.{table} ({columns}) VALUES {values}"


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
async def test_a_shape_counts_each_record_for_the_person_whose_answer_kept_it() -> None:
    """The statement run over ten shapes, nine of two counted records each. `SHAPE`:
    Ana's answers kept both, and Cy pinned one since. `PINNED`: Ana's and Ben's answers
    kept one each, and Cy pinned both since. `LOST`: Dee's and Ana's answers kept one
    each, Ben revised Ana's since without changing its text, and the history holds no
    version of Dee's. `CASED`: two answers of Ana's kept one each, under two cases of her
    name. `ERASED`: the answers of an erased person and of an erased service account kept
    one each, Cy and Ben pinned them since, and the two count as one person. `GRADED`:
    Ana's and Ben's answers kept one each, both classed `high`, so no spec may copy
    either and the shape is not answered. `LABELLED`: one record under a label set and
    one carrying a removal, not answered either. `MIXED`: two answers of Ana's kept one
    each, one classed `high`, and the shape is answered, since a spec may copy the other.
    `ONCE`: one record, under the run threshold. `FOLDED`: two answers of Dee's kept one
    each, and the one with no version in the history names her in another case. Fails
    when a record counts for the writer of its newest version: `SHAPE` and `ERASED` would
    count two people and be proposed at two, and `PINNED` one and not be. Fails too when
    a version under another trace, or a version of the same key in another org,
    namespace, agent, user or session or of another type, names the person, or when a
    record of Ben's that the heads leave out is counted (of another live source of the
    same name, keyed under another source's name, under another trace, deleted,
    superseded, older than the window, of another type, or of another org, namespace,
    agent, user or session): each gives `SHAPE` a second person."""
    # A record of a removed live source of the same name, which Ben's answer kept.
    removed = _version(SHAPE, 9, 10, BEN, source_id="src-old")
    kept = [
        # An earlier version of a record under no trace of the live plane names nobody,
        # and neither does one of the same key that another tenant, agent, user or session
        # holds, or one of another type.
        _version(SHAPE, 1, 5, DEE, trace="import:batch"),
        _version(SHAPE, 1, 4, DEE, org="other"),
        _version(SHAPE, 1, 4, DEE, namespace="other"),
        _version(SHAPE, 1, 4, DEE, agent="bot"),
        _version(SHAPE, 1, 4, DEE, user_id="u1"),
        _version(SHAPE, 1, 4, DEE, session_id="s1"),
        _version(SHAPE, 1, 4, DEE, memory_type="fact"),
        _version(SHAPE, 1, 10, ANA),
        _version(SHAPE, 2, 10, ANA),
        removed,
        _version(PINNED, 3, 10, ANA),
        _version(PINNED, 4, 10, BEN),
        _version(LOST, 6, 10, ANA),
        _version(CASED, 7, 10, ANA),
        _version(ERASED, 10, 10, "human:<erased>"),
        _version(ERASED, 11, 10, "process:<erased>"),
        _version(GRADED, 12, 10, ANA),
        _version(GRADED, 13, 10, BEN),
        _version(FOLDED, 15, 10, DEE),
        _version(MIXED, 17, 10, ANA),
        _version(ONCE, 20, 10, ANA),
    ]
    since = [
        _version(SHAPE, 2, 20, CY),
        _version(PINNED, 3, 20, CY),
        _version(PINNED, 4, 20, CY),
        _version(LOST, 6, 20, BEN),
        _version(ERASED, 10, 20, CY),
        _version(ERASED, 11, 20, BEN),
    ]
    heads = [
        _version(SHAPE, 1, 10, ANA),
        *since,
        removed,
        _version(SHAPE, 23, 10, BEN, memory_type="fact"),
        _version(SHAPE, 24, 10, BEN, org="other"),
        _version(SHAPE, 25, 10, BEN, namespace="other"),
        _version(SHAPE, 26, 10, BEN, agent="bot"),
        _version(SHAPE, 27, 10, BEN, user_id="u1"),
        _version(SHAPE, 28, 10, BEN, session_id="s1"),
        # A record keyed under another live source's name, and one under no trace of the
        # live plane.
        _version(SHAPE, 29, 10, BEN, name="orders"),
        _version(SHAPE, 30, 10, BEN, trace="import:batch"),
        _version(LOST, 5, 10, DEE),
        _version(CASED, 7, 10, ANA),
        _version(CASED, 8, 10, "human:Ana@Example.com"),
        _version(FOLDED, 14, 10, "human:Dee@Example.com"),
        _version(FOLDED, 15, 10, DEE),
        _version(MIXED, 17, 10, ANA),
        _version(ONCE, 20, 10, ANA),
    ]
    odd_heads = [
        _head(SHAPE, 20, BEN, tombstoned=True),
        _head(SHAPE, 21, BEN, status="superseded"),
        _head(SHAPE, 22, BEN, age_days=30),
        _head(GRADED, 12, ANA, sensitivity="high"),
        _head(GRADED, 13, BEN, sensitivity="high"),
        _head(MIXED, 16, ANA, sensitivity="high"),
        _head(LABELLED, 18, ANA, label_set_id=7),
        _head(LABELLED, 19, BEN, reach_removed="group:left"),
    ]
    history = [*kept, *since, _version(CASED, 8, 10, "human:Ana@Example.com")]
    local = LocalCH(
        ddl("memory"),
        ddl("memory_versions"),
        _stored("memory", *heads),
        _stored("memory", *odd_heads, columns=_HEAD_COLUMNS),
        _stored("memory_versions", *history),
    )

    async def past(min_principals: int, skip: Sequence[str] = ()) -> list[ShapeCount]:
        return await store.shapes_past(
            "acme",
            "team",
            "events",
            "src-events",
            min_runs=2,
            min_principals=min_principals,
            days=14,
            skip=list(skip),
            ch=local,  # type: ignore[arg-type]
        )

    assert await past(1) == [
        ShapeCount(SHAPE, 2, 1),
        ShapeCount(PINNED, 2, 2),
        ShapeCount(LOST, 2, 2),
        ShapeCount(CASED, 2, 1),
        ShapeCount(ERASED, 2, 1),
        ShapeCount(FOLDED, 2, 1),
        ShapeCount(MIXED, 2, 1),
    ]
    assert await past(2) == [ShapeCount(PINNED, 2, 2), ShapeCount(LOST, 2, 2)]
    # A shape left out is not answered, and the heads of `LOST` name two people.
    assert await past(2, skip=[PINNED]) == [ShapeCount(LOST, 2, 2)]
    assert await past(2, skip=[LOST]) == [ShapeCount(PINNED, 2, 2)]


async def test_the_newest_keys_of_each_shape_are_read_in_one_statement() -> None:
    """Fails when the read filters the shapes after reading every record of the source,
    reads a record a spec may not copy (labelled, carrying a removal, classed `high` or in
    the namespace's shadow) or one of a removed live source of the same name, or when a
    list of no shape is sent."""
    ch = _Recording([{"memory_key": f"proven_query:events:{SHAPE}:abc"}])
    keys = await store.shape_keys(
        "acme", "team", "events", "src-events", [SHAPE, "f" * 12], per_shape=8, ch=ch
    )
    assert keys == [f"proven_query:events:{SHAPE}:abc"]
    sql, params = ch.sent[0]
    # One primary-key range per shape, and no other of the source's records.
    assert "AND (startsWith(memory_key, {s0:String}) OR startsWith(memory_key, {s1:String}))" in sql
    assert (params["s0"], params["s1"]) == (
        f"proven_query:events:{SHAPE}:",
        f"proven_query:events:{'f' * 12}:",
    )
    assert "prefix" not in params and "IN {shapes" not in sql
    # With no label loader the condition is the namespace's own rows: no shadow.
    assert "org = {org:String} AND (namespace = {ls_t0:String})" in sql
    assert params["ls_t0"] == "team"
    assert "JSONExtractString(value, 'source_id') = {source_id:String}" in sql
    assert params["source_id"] == "src-events"
    assert "AND sensitivity != 'high'" in sql
    assert "AND label_set_id = 0 AND empty(reach_removed)" in sql
    # `version` orders writes within one second, which `created_at` does not.
    assert "ORDER BY version DESC, memory_key" in sql
    assert "LIMIT {per_shape:UInt8} BY splitByChar(':', memory_key)[3]" in sql
    assert params["per_shape"] == 8
    assert (
        await store.shape_keys("acme", "team", "events", "src-events", [], per_shape=8, ch=ch) == []
    )
    assert len(ch.sent) == 1

"""`live.query` reductions: a call that sends `reduce` reads its source once, stores every
row as its handle and answers the groups reduced in Loom's store, under the input's
totals and handle; a reduction of a stored handle reads nothing upstream and answers an
unknown, foreign or out-of-reach handle as a page read does. A plan the operation's
columns refuse sends nothing; a result that cannot be stored is dropped, never reduced
here instead."""

from __future__ import annotations

import json
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import timedelta
from types import SimpleNamespace
from typing import Any

import pytest

from server.auth import reach as auth_reach
from server.core import read_envelope
from server.core.datetimes import utc_now
from server.core.errors import OverloadedError, ValidationError
from server.core.read_envelope import ReplyBudget
from server.live.api.models import LiveCallIn, LiveCallResult, LiveQueryInput, LiveQueryOutput
from server.live.app import broker, handles, query
from server.live.app.handles import HandleOrigin, HandleRows
from server.live.domain import digests, outcomes, receipts
from server.live.domain.jsonrows import RESERVE_CHUNK, row_text
from server.live.domain.reduce import Resolved
from server.live.store import handles as handles_store
from server.observability import audit
from server.operations.base import Role
from server.settings import settings
from tests.fixtures.live.audience import ALONE, GROUP, real_reach
from tests.fixtures.live.clickhouse import ch_operation
from tests.fixtures.live.handles import MemoryHandles, RowsEngine, serve
from tests.fixtures.live.registrations import ScriptedReach, reach
from tests.unit.clock_fake import ManualClock

_COLUMNS = (("id", "UInt64"), ("status", "String"))
_PLAN = {"group_by": ["status"], "aggregates": [{"fn": "count"}]}
_COUNTED = [('"a"', 2), ('"b"', 1)]


@dataclass
class Reducer:
    """`reduce_rows` answering the rows a test sets, at most one past the plan's limit,
    beside the rows `store` holds for the handle once `during` ran, as what changed while
    the statement ran; it records each read, and `fail` raises instead."""

    store: MemoryHandles
    rows: list[tuple[Any, ...]] = field(default_factory=list)
    reads: list[dict[str, Any]] = field(default_factory=list)
    fail: BaseException | None = None
    during: Callable[[], None] | None = None

    async def __call__(self, resolved: Resolved, **kw: Any) -> tuple[list[tuple[Any, ...]], int]:
        self.reads.append({"resolved": resolved, **kw})
        if self.fail is not None:
            raise self.fail
        if self.during is not None:
            self.during()
        rows_in = self.store.rows_read(kw["org"], kw["handle_id"], kw["principal"])
        return self.rows[: resolved.limit + 1], rows_in


@dataclass(eq=False)
class RoleReach(ScriptedReach):
    """A reach whose verdict a test sets per namespace and role."""

    roles: dict[tuple[str, Role], bool | None] = field(default_factory=dict)

    async def admits(self, namespace: str, role: Role = Role.VIEWER) -> bool | None:
        if (namespace, role) in self.roles:
            return self.roles[(namespace, role)]
        return await super().admits(namespace, role)


def _reach(subject: str = "alice@example.com", **kw: Any) -> RoleReach:
    base = reach(subject=subject)
    return RoleReach(org=base.org, subject=subject, principal=base.principal, **kw)


@pytest.fixture
def held(monkeypatch: pytest.MonkeyPatch) -> MemoryHandles:
    store = MemoryHandles().install(monkeypatch)
    monkeypatch.setattr(handles, "utc_now", store.now)
    return store


@pytest.fixture
def reducer(monkeypatch: pytest.MonkeyPatch, held: MemoryHandles) -> Reducer:
    r = Reducer(held, rows=list(_COUNTED))
    monkeypatch.setattr(handles_store, "reduce_rows", r)
    return r


@pytest.fixture(autouse=True)
def audited(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []

    async def emit_many(event_type: str, **kw: Any) -> None:
        rows.append({"event_type": event_type, **kw})

    monkeypatch.setattr(audit, "emit_many", emit_many)
    return rows


@pytest.fixture
def engine() -> RowsEngine:
    return RowsEngine(results={"daily": [[1, "a"], [2, "a"], [3, "b"]]})


def _serve(
    monkeypatch: pytest.MonkeyPatch,
    engine: RowsEngine,
    who: ScriptedReach | None = None,
    audience: tuple[str, ...] = (),
) -> ScriptedReach:
    op = ch_operation(columns=_COLUMNS, params=(), audience=audience)
    return serve(monkeypatch, engine, [op], who=who or _reach())


async def _call(
    chars: int | None = None, params: dict[str, Any] | None = None, **call: Any
) -> LiveQueryOutput:
    request = LiveQueryInput(
        org="acme", calls=[LiveCallIn(op="team/events/daily", params=params or {}, **call)]
    )
    if chars is None:
        return await query.handle_live_query(request)
    with read_envelope.bind_budget(ReplyBudget(chars=chars, bound_by="call")):
        return await query.handle_live_query(request)


async def _reduce(
    handle_id: str, plan: dict[str, Any] = _PLAN, chars: int | None = None, **kw: Any
) -> LiveQueryOutput:
    request = LiveQueryInput(org="acme", handle=handle_id, reduce=plan, **kw)
    if chars is None:
        return await query.handle_live_query(request)
    with read_envelope.bind_budget(ReplyBudget(chars=chars, bound_by="call")):
        return await query.handle_live_query(request)


def _one(out: LiveQueryOutput) -> LiveCallResult:
    [c] = out.calls
    return c


# ---- a reduction on the call


async def test_a_reduce_call_reads_once_stores_every_row_and_answers_the_groups(
    held: MemoryHandles,
    reducer: Reducer,
    audited: list[dict[str, Any]],
    engine: RowsEngine,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    who = _serve(monkeypatch, engine)
    c = _one(await _call(reduce=_PLAN))
    assert len(engine.calls) == 1
    assert (c.status, c.reason) == ("ok", None)
    assert c.columns == [("status", "String"), ("count", "UInt64")]
    assert c.rows == [{"status": "a", "count": 2}, {"status": "b", "count": 1}]
    # The totals are the input's; the groups are the rows the reply carries.
    assert (c.row_count, c.rows_total, c.truncated, c.cut) == (2, 3, False, None)
    assert c.handle is not None and c.handle.rows_total == 3
    # The handle holds every row read, the call that made it on its first page.
    stored = held.of(c.handle.id)
    assert sum(p["row_count"] for p in stored) == 3
    assert stored[0]["call"] and '"reduce"' in stored[0]["call"]
    [read] = reducer.reads
    assert read["handle_id"] == c.handle.id and read["principal"] == who.principal
    assert list(read["namespaces"]) == ["team"]
    # The receipt names the handle and the plan, and the reply's rows recompute it.
    plan = {**_PLAN, "aggregates": [{"fn": "count", "column": None}], "order": [], "limit": 1000}
    assert c.receipt is not None
    assert (c.receipt.op, c.receipt.params, c.receipt.rows) == (f"handle:{c.handle.id}", plan, 2)
    assert c.receipt.params_digest == digests.params_digest(plan)
    rows = [["a", 2], ["b", 1]]
    assert c.receipt.digest == receipts.result_digest(
        c.receipt.op, c.receipt.params_digest, c.columns, rows
    )
    [row] = audited
    assert (row["event_type"], row["org"], row["namespace"]) == ("live.reduce", "acme", "team")
    assert row["subjects"] == [
        {
            "handle_id": c.handle.id,
            "op_address": "team/events/daily",
            "plan_digest": c.receipt.params_digest,
            "receipt_digest": c.receipt.digest,
            "rows_in": 3,
            "groups": 2,
            "truncated": False,
        }
    ]


async def test_an_unknown_column_is_refused_before_anything_is_sent(
    held: MemoryHandles, reducer: Reducer, engine: RowsEngine, monkeypatch: pytest.MonkeyPatch
) -> None:
    _serve(monkeypatch, engine)
    c = _one(await _call(reduce={"group_by": ["stauts"]}))
    assert (c.status, c.reason) == ("refused", "param_invalid")
    assert c.rewrite == {
        "param": "reduce.group_by",
        "schema": {"columns": ["id", "status"]},
        "value": "stauts",
        "text": "stauts is not a column of this result. Its columns: id, status.",
    }
    assert engine.calls == [] and reducer.reads == [] and held.rows == []


@pytest.mark.parametrize(
    ("extra", "value"),
    [({"max_rows": 5}, 5), ({"fields": ["id"]}, ["id"]), ({"estimate_only": True}, True)],
)
async def test_a_reduce_call_reads_the_whole_result(
    held: MemoryHandles,
    reducer: Reducer,
    engine: RowsEngine,
    monkeypatch: pytest.MonkeyPatch,
    extra: dict[str, Any],
    value: Any,
) -> None:
    _serve(monkeypatch, engine)
    c = _one(await _call(reduce=_PLAN, **extra))
    [name] = extra
    assert (c.status, c.reason) == ("refused", "param_invalid")
    assert c.rewrite == {
        "param": name,
        "schema": None,
        "value": value,
        "text": f"reduce works on the whole result; drop {name}.",
    }
    assert engine.calls == []


async def test_a_result_that_cannot_be_stored_is_dropped_not_reduced(
    held: MemoryHandles, reducer: Reducer, engine: RowsEngine, monkeypatch: pytest.MonkeyPatch
) -> None:
    _serve(monkeypatch, engine)
    held.fleet = False
    c = _one(await _call(reduce=_PLAN))
    assert (c.status, c.reason, c.retry_after_s) == ("unavailable", "budget", 30)
    assert c.rewrite == {"text": outcomes.REDUCE_UNSTORED.format(retry_after_s=30)}
    assert c.rows is None and c.handle is None and c.receipt is None
    assert len(engine.calls) == 1 and reducer.reads == []


async def test_a_reduce_call_whose_read_filled_the_process_bound_answers_its_groups(
    held: MemoryHandles, reducer: Reducer, engine: RowsEngine, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The groups stand for rows the call's read holds already, so they count past the
    process's bound on live rows, which that read filled."""
    _serve(monkeypatch, engine)
    monkeypatch.setattr(broker, "result_bytes_per_process", lambda: RESERVE_CHUNK)
    held_while_reduced: list[int] = []
    reducer.during = lambda: held_while_reduced.append(broker._RESULTS.reserved)
    c = _one(await _call(reduce=_PLAN))
    assert held_while_reduced == [RESERVE_CHUNK]
    assert (c.status, c.row_count, c.rows_total) == ("ok", 2, 3)
    assert broker._RESULTS.reserved == 0


async def test_a_routed_call_refuses_reduce_and_routes_nothing(
    held: MemoryHandles, reducer: Reducer, engine: RowsEngine, monkeypatch: pytest.MonkeyPatch
) -> None:
    _serve(monkeypatch, engine)
    routed: list[LiveCallIn] = []

    async def router(
        org: str, namespace: str, name: str, call: LiveCallIn, reach: Any, deadline: float
    ) -> LiveCallResult:
        routed.append(call)
        return LiveCallResult(id="", op=call.op, status="ok")

    monkeypatch.setattr(query, "_ROUTERS", {"composite": router})
    call = LiveCallIn.model_validate({"op": "team/composite/weekly", "reduce": _PLAN})
    request = LiveQueryInput(org="acme", calls=[call])
    c = _one(await query.handle_live_query(request))
    assert (c.status, c.reason, c.source) == ("refused", "param_invalid", None)
    assert c.rewrite == {
        "param": "reduce",
        "schema": None,
        "value": None,
        "text": "A composite operation does not reduce its rows; drop reduce.",
    }
    assert routed == [] and engine.calls == [] and held.rows == []


async def test_a_call_that_read_no_row_reduces_to_none_with_no_handle(
    held: MemoryHandles, reducer: Reducer, engine: RowsEngine, monkeypatch: pytest.MonkeyPatch
) -> None:
    engine.results["daily"] = []
    _serve(monkeypatch, engine)
    whole = _one(
        await _call(reduce={"aggregates": [{"fn": "count"}, {"fn": "max", "column": "id"}]})
    )
    assert (whole.status, whole.rows, whole.rows_total) == ("ok", [{"count": 0, "max_id": None}], 0)
    assert whole.handle is None and whole.receipt is not None
    assert whole.receipt.op == "team/events/daily"
    assert whole.receipt.digest == receipts.result_digest(
        "team/events/daily", whole.receipt.params_digest, whole.columns or [], [[0, None]]
    )
    grouped = _one(await _call(reduce=_PLAN))
    assert (grouped.row_count, grouped.rows) == (0, [])
    assert held.rows == [] and reducer.reads == []


async def test_the_receipt_of_a_call_that_read_no_row_names_its_parameters(
    held: MemoryHandles, reducer: Reducer, engine: RowsEngine, monkeypatch: pytest.MonkeyPatch
) -> None:
    engine.results["daily"] = []
    serve(monkeypatch, engine, [ch_operation(columns=_COLUMNS)], who=_reach())
    plan = {
        "group_by": [],
        "aggregates": [{"fn": "count", "column": None}],
        "order": [],
        "limit": 1000,
    }
    got = []
    for service in ("api", "web"):
        c = _one(await _call(params={"service": service}, reduce={"aggregates": [{"fn": "count"}]}))
        assert c.receipt is not None and c.receipt.op == "team/events/daily"
        assert c.receipt.params == {"params": {"service": service}, "reduce": plan}
        assert c.receipt.params_digest == digests.params_digest(c.receipt.params)
        assert c.receipt.digest == receipts.result_digest(
            "team/events/daily", c.receipt.params_digest, c.columns or [], [[0]]
        )
        got.append(c.receipt.digest)
    # The same rows from two windows of the operation are two results.
    assert got[0] != got[1]


async def test_more_groups_than_the_limit_are_cut_with_a_next_that_asks_for_more(
    held: MemoryHandles, reducer: Reducer, engine: RowsEngine, monkeypatch: pytest.MonkeyPatch
) -> None:
    _serve(monkeypatch, engine)
    reducer.rows = [(f'"{s}"', 1) for s in "abcdef"]
    c = _one(await _call(reduce={**_PLAN, "limit": 2}))
    assert c.row_count == 2 and c.truncated and c.rows_total == 3
    assert c.cut is not None and c.cut.reason == "limit" and c.cut.next is not None
    assert c.handle is not None
    assert c.cut.next.arguments == {
        "handle": c.handle.id,
        "reduce": {
            "group_by": ["status"],
            "aggregates": [{"fn": "count", "column": None}],
            "order": [],
            "limit": 10_000,
        },
    }
    # The widened plan reads the same handle and answers the groups.
    wider = _one(await query.handle_live_query(LiveQueryInput(org="acme", **c.cut.next.arguments)))
    assert (wider.id, wider.op, wider.row_count, wider.truncated) == (
        "reduce",
        "team/events/daily",
        6,
        False,
    )
    assert len(engine.calls) == 1
    # The wider call answers in the format the reduction asked for.
    tabled = _one(await _reduce(c.handle.id, {**_PLAN, "limit": 2}, format="csv"))
    assert tabled.cut is not None and tabled.cut.next is not None
    assert tabled.cut.next.arguments == {**c.cut.next.arguments, "format": "csv"}
    # At the widest limit there is nothing more to ask for.
    reducer.rows = [(f'"{i}"', 1) for i in range(10_001)]
    widest = _one(await _reduce(c.handle.id, {**_PLAN, "limit": 10_000}))
    assert widest.truncated and widest.cut is not None and widest.cut.next is None


async def test_a_group_table_cut_to_the_budget_pages_its_own_handle(
    held: MemoryHandles, reducer: Reducer, engine: RowsEngine, monkeypatch: pytest.MonkeyPatch
) -> None:
    _serve(monkeypatch, engine)
    reducer.rows = [(f'"group-{i:04d}"', i) for i in range(400)]
    c = _one(await _call(chars=4_000, reduce={**_PLAN, "limit": 10_000}))
    assert 0 < c.row_count < 400 and c.truncated
    assert c.cut is not None and c.cut.reason == "reply_budget" and c.cut.next is not None
    # The answer names the input's handle; next pages a handle of the groups.
    assert c.handle is not None and c.handle.rows_total == 3
    assert c.cut.next.arguments["handle"] != c.handle.id
    page = _one(await query.handle_live_query(LiveQueryInput(org="acme", **c.cut.next.arguments)))
    assert page.rows is not None and page.rows[0] == {
        "status": f"group-{c.row_count:04d}",
        "count": c.row_count,
    }
    groups = held.of(c.cut.next.arguments["handle"])
    assert sum(p["row_count"] for p in groups) == 400
    assert (groups[0]["rows_total"], groups[0]["total_exact"]) == (400, 1)
    assert '"reduce"' in groups[0]["call"]


async def test_a_cut_group_table_past_the_limit_says_more_groups_exist(
    held: MemoryHandles, reducer: Reducer, engine: RowsEngine, monkeypatch: pytest.MonkeyPatch
) -> None:
    _serve(monkeypatch, engine)
    reducer.rows = [(f'"group-{i:04d}"', i) for i in range(500)]
    c = _one(await _call(chars=4_000, reduce={**_PLAN, "limit": 400}))
    assert 0 < c.row_count < 400 and c.truncated
    assert c.cut is not None and c.cut.reason == "reply_budget" and c.cut.next is not None
    # The handle of the groups holds the plan's limit of them, and at least one more exists.
    group_id = c.cut.next.arguments["handle"]
    groups = held.of(group_id)
    assert sum(p["row_count"] for p in groups) == 400
    assert (groups[0]["rows_total"], groups[0]["total_exact"]) == (401, 0)
    # Read to its end, it still says so.
    page = _one(
        await query.handle_live_query(LiveQueryInput(org="acme", handle=group_id, limit=10_000))
    )
    assert (page.row_count, page.truncated, page.cut) == (400, True, None)
    assert (page.rows_total, page.rows_total_at_least) == (None, 401)
    # The answer's handle and its receipt's plan, with a larger limit, answer the rest.
    assert c.handle is not None and c.receipt is not None
    wider = _one(await _reduce(c.handle.id, {**c.receipt.params, "limit": 10_000}))
    assert (wider.row_count, wider.truncated) == (500, False)


async def test_an_inexact_input_reduces_to_partial(
    held: MemoryHandles,
    reducer: Reducer,
    audited: list[dict[str, Any]],
    engine: RowsEngine,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    engine.max_bytes = 20  # the read stops at the third row's bytes
    _serve(monkeypatch, engine)
    c = _one(await _call(reduce=_PLAN))
    assert c.status == "partial" and c.truncated
    assert c.handle is not None
    assert c.rows_total is None and c.rows_total_at_least == c.handle.rows_total_at_least == 3
    assert sum(p["row_count"] for p in held.of(c.handle.id)) == 2
    # The audit row counts the stored rows reduced, not the input's lower bound.
    [row] = audited
    assert row["subjects"][0]["rows_in"] == 2


@pytest.mark.parametrize(("code", "reason"), [(159, "deadline"), (396, "bytes")])
async def test_a_statement_its_bound_stopped_answers_cut_off_with_the_input(
    held: MemoryHandles,
    reducer: Reducer,
    engine: RowsEngine,
    monkeypatch: pytest.MonkeyPatch,
    code: int,
    reason: str,
) -> None:
    _serve(monkeypatch, engine)
    reducer.fail = RuntimeError(f"Code: {code}. DB::Exception: stopped")
    c = _one(await _call(reduce=_PLAN))
    assert (c.status, c.reason, c.rows, c.truncated) == ("cut_off", reason, None, True)
    assert c.handle is not None and c.rows_total == 3


async def test_any_other_store_error_escapes(
    held: MemoryHandles, reducer: Reducer, engine: RowsEngine, monkeypatch: pytest.MonkeyPatch
) -> None:
    _serve(monkeypatch, engine)
    reducer.fail = RuntimeError("Code: 241. DB::Exception: memory")
    with pytest.raises(RuntimeError):
        await _call(reduce=_PLAN)


async def test_the_statement_has_the_request_time_left_within_the_source_limit(
    held: MemoryHandles, reducer: Reducer, engine: RowsEngine, monkeypatch: pytest.MonkeyPatch
) -> None:
    _serve(monkeypatch, engine)
    # The request's clock stands still, from the instant the broker's deadlines start at.
    clock = SimpleNamespace(monotonic=ManualClock(t=time.monotonic()).monotonic)
    monkeypatch.setattr(query, "time", clock)
    monkeypatch.setattr(handles, "time", clock)
    c = _one(await _call(reduce=_PLAN))
    # The whole seconds of the request's 30, less its publication reserve; the source
    # allows 60 s.
    assert reducer.reads[-1]["max_execution_s"] == 29
    assert reducer.reads[-1]["max_bytes"] == settings.live_result_max_bytes
    # A request with no time left still gives the statement a second.
    monkeypatch.setattr(settings, "live_query_deadline_s", 0.1)
    assert c.handle is not None
    await _reduce(c.handle.id)
    assert reducer.reads[-1]["max_execution_s"] == 1


# ---- a reduction of a stored handle


async def _stored(
    who: ScriptedReach,
    rows: int = 60,
    *,
    ttl_s: float = 900,
    audience: tuple[str, ...] = (),
    call: dict[str, Any] | None = None,
    namespaces: tuple[str, ...] = ("team",),
) -> str:
    """The handle of `rows` rows of the operation in each of `namespaces`, as a cut call
    stores it, made by `call`."""
    [ref] = await handles.store(
        "acme",
        [
            HandleRows(
                rows_by_namespace={
                    ns: [[i, "a" if i % 3 else "b"] for i in range(rows)] for ns in namespaces
                },
                columns=_COLUMNS,
                origin=HandleOrigin(
                    source_id="src-team-events",
                    source_name="events",
                    op_address="team/events/daily",
                    audience=audience,
                    call=call or {"op": "team/events/daily", "params": {}},
                ),
            )
        ],
        owner=handles.owner_of(who),
        ttl_s=ttl_s,
    )
    assert ref is not None
    return ref.handle_id


async def test_a_handle_reduction_reads_no_upstream(
    held: MemoryHandles,
    reducer: Reducer,
    audited: list[dict[str, Any]],
    engine: RowsEngine,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    handle_id = await _stored(_serve(monkeypatch, engine))
    c = _one(await _reduce(handle_id, format="table"))
    assert engine.calls == []
    assert (c.id, c.op, c.status, c.row_count, c.rows_total) == (
        "reduce",
        "team/events/daily",
        "ok",
        2,
        60,
    )
    assert c.rows == [["a", 2], ["b", 1]]
    assert c.handle is not None and c.handle.id == handle_id
    assert c.receipt is not None and c.receipt.op == f"handle:{handle_id}"
    [read] = reducer.reads
    assert read["handle_id"] == handle_id and list(read["namespaces"]) == ["team"]
    assert [row["subjects"][0]["rows_in"] for row in audited] == [60]


async def test_an_unknown_or_foreign_handle_answers_as_missing(
    held: MemoryHandles, reducer: Reducer, engine: RowsEngine, monkeypatch: pytest.MonkeyPatch
) -> None:
    handle_id = await _stored(_serve(monkeypatch, engine))
    unknown = await _reduce(handle_id[:-4] + "0000")
    monkeypatch.setattr(query.broker, "request_reach", lambda auth: _reach("bob@example.com"))
    foreign = await _reduce(handle_id)
    for out in (unknown, foreign):
        c = _one(out)
        assert (c.id, c.status, c.reason) == ("reduce", "not_found", "handle_not_found")
        assert c.rewrite == {"text": outcomes.HANDLE_NOT_FOUND}
    assert unknown.model_dump(exclude={"request_id"}) == foreign.model_dump(exclude={"request_id"})
    assert reducer.reads == []


async def test_a_handle_out_of_reach_answers_as_missing(
    held: MemoryHandles, reducer: Reducer, engine: RowsEngine, monkeypatch: pytest.MonkeyPatch
) -> None:
    alice = _reach()
    _serve(monkeypatch, engine, who=alice)
    handle_id = await _stored(alice, audience=("role:admin",))
    # The admin role the operation's audience asks for is gone; viewer stays.
    alice.roles[("team", Role.ADMIN)] = False
    c = _one(await _reduce(handle_id))
    assert (c.status, c.reason) == ("not_found", "handle_not_found")
    # The namespace is gone.
    alice.roles.clear()
    alice.verdicts["team"] = False
    c = _one(await _reduce(handle_id))
    assert (c.status, c.reason) == ("not_found", "handle_not_found")
    assert reducer.reads == []
    # A reach that cannot be verified refuses.
    alice.verdicts["team"] = None
    with pytest.raises(OverloadedError):
        await _reduce(handle_id)


async def test_a_handle_filed_under_two_namespaces_is_checked_and_audited_in_each(
    held: MemoryHandles,
    reducer: Reducer,
    audited: list[dict[str, Any]],
    engine: RowsEngine,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    alice = _reach()
    _serve(monkeypatch, engine, who=alice)
    handle_id = await _stored(alice, namespaces=("team", "ops"))
    reducer.rows = [(f'"group-{i:04d}"', i) for i in range(400)]
    c = _one(await _reduce(handle_id, {**_PLAN, "limit": 10_000}, chars=4_000))
    [read] = reducer.reads
    assert list(read["namespaces"]) == ["team", "ops"]
    assert {ns for ns, _ in alice.reads} == {"team", "ops"}
    assert sorted(row["namespace"] for row in audited) == ["ops", "team"]
    # The counts mix both namespaces' rows, so neither namespace's row holds them.
    assert c.receipt is not None
    named = {
        "handle_id": handle_id,
        "op_address": "team/events/daily",
        "plan_digest": c.receipt.params_digest,
    }
    assert [row["subjects"] for row in audited] == [[named], [named]]
    # A group mixes the rows of both namespaces, so no one namespace may file the groups
    # as a handle: the cut names no next.
    assert c.truncated and c.cut is not None and c.cut.reason == "reply_budget"
    assert c.cut.next is None
    assert c.handle is not None and c.handle.id == handle_id
    assert {r["handle_id"] for r in held.rows} == {handle_id}
    # A grant lost on the second namespace answers as an unknown handle.
    alice.verdicts["ops"] = False
    gone = _one(await _reduce(handle_id))
    assert (gone.status, gone.reason) == ("not_found", "handle_not_found")
    assert len(reducer.reads) == 1


async def test_an_expired_handle_names_the_call_that_makes_it_again(
    held: MemoryHandles, reducer: Reducer, engine: RowsEngine, monkeypatch: pytest.MonkeyPatch
) -> None:
    handle_id = await _stored(_serve(monkeypatch, engine), ttl_s=60)
    held.skew = timedelta(seconds=61)
    with pytest.raises(ValidationError) as refused:
        await _reduce(handle_id)
    extra = refused.value.extra
    assert extra["reason"] == "handle_expired"
    assert extra["next"]["arguments"]["calls"][0]["op"] == "team/events/daily"
    assert reducer.reads == []


async def test_a_refused_plan_over_a_handle_names_the_handle_columns(
    held: MemoryHandles, reducer: Reducer, engine: RowsEngine, monkeypatch: pytest.MonkeyPatch
) -> None:
    handle_id = await _stored(_serve(monkeypatch, engine))
    c = _one(await _reduce(handle_id, {"aggregates": [{"fn": "sum", "column": "status"}]}))
    assert (c.id, c.status, c.reason) == ("reduce", "refused", "param_invalid")
    assert c.rewrite is not None and c.rewrite["param"] == "reduce.aggregates[0].fn"
    assert reducer.reads == []


async def test_a_handle_expired_or_erased_while_it_is_reduced_answers_as_a_page_read(
    held: MemoryHandles,
    reducer: Reducer,
    audited: list[dict[str, Any]],
    engine: RowsEngine,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    handle_id = await _stored(_serve(monkeypatch, engine), ttl_s=60)
    reducer.during = lambda: setattr(held, "skew", timedelta(seconds=61))
    with pytest.raises(ValidationError) as refused:
        await _reduce(handle_id)
    assert refused.value.extra["reason"] == "handle_expired"
    held.skew = timedelta(0)
    reducer.during = held.rows.clear
    c = _one(await _reduce(handle_id))
    assert (c.id, c.status, c.reason) == ("reduce", "not_found", "handle_not_found")
    # A call's own handle, erased before it is reduced, answers the same.
    reducer.during = held.rows.clear
    called = _one(await _call(reduce=_PLAN))
    assert (called.status, called.reason, called.rows) == ("not_found", "handle_not_found", None)
    # The operation exists: the call keeps its source and the handle's sentence.
    assert called.rewrite == {"text": outcomes.HANDLE_NOT_FOUND}
    assert called.source is not None
    assert audited == []


async def test_groups_count_against_the_process_bound_on_live_rows(
    held: MemoryHandles,
    reducer: Reducer,
    audited: list[dict[str, Any]],
    engine: RowsEngine,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    handle_id = await _stored(_serve(monkeypatch, engine))
    asked: list[int] = []

    def reserve(n: int) -> bool:
        asked.append(n)
        return len(asked) > 1

    monkeypatch.setattr(broker, "reserve_result_bytes", reserve)
    # Refused, the groups read are dropped.
    out = await _reduce(handle_id)
    refused = _one(out)
    assert (refused.status, refused.reason, refused.rows) == ("skipped", "budget", None)
    assert refused.truncated and out.truncated
    assert refused.handle is not None and refused.handle.id == handle_id
    assert audited == []
    # Granted, the groups' bytes are held.
    c = _one(await _reduce(handle_id))
    assert (c.status, c.row_count) == ("ok", 2)
    assert asked == [sum(len(row_text(r)) for r in (("a", 2), ("b", 1)))] * 2


async def test_a_group_handle_expires_no_later_than_its_input(
    held: MemoryHandles, reducer: Reducer, engine: RowsEngine, monkeypatch: pytest.MonkeyPatch
) -> None:
    handle_id = await _stored(_serve(monkeypatch, engine), ttl_s=120)
    reducer.rows = [(f'"group-{i:04d}"', i) for i in range(400)]
    c = _one(await _reduce(handle_id, {**_PLAN, "limit": 10_000}, chars=4_000))
    assert c.cut is not None and c.cut.next is not None and c.handle is not None
    assert c.handle.expires_at < held.now() + timedelta(seconds=settings.live_handle_ttl_s)
    groups = held.of(c.cut.next.arguments["handle"])
    assert groups and {p["expires_at"] for p in groups} == {c.handle.expires_at}


async def test_a_group_handle_makes_its_groups_again_from_the_whole_result(
    held: MemoryHandles, reducer: Reducer, engine: RowsEngine, monkeypatch: pytest.MonkeyPatch
) -> None:
    made_by = {
        "op": "team/events/daily",
        "params": {},
        "max_rows": 60,
        "fields": ["id", "status"],
        "format": "table",
    }
    handle_id = await _stored(_serve(monkeypatch, engine), call=made_by)
    reducer.rows = [(f'"group-{i:04d}"', i) for i in range(400)]
    c = _one(await _reduce(handle_id, {**_PLAN, "limit": 10_000}, chars=4_000))
    assert c.cut is not None and c.cut.next is not None and c.receipt is not None
    [head] = [p for p in held.of(c.cut.next.arguments["handle"]) if p["page"] == 0]
    # A reduction reads the whole result, so the call that makes it again bounds none.
    assert json.loads(head["call"]) == {
        "op": "team/events/daily",
        "params": {},
        "format": "table",
        "reduce": c.receipt.params,
    }


async def test_the_groups_of_a_group_handle_name_no_call_to_make_them_again(
    held: MemoryHandles, reducer: Reducer, engine: RowsEngine, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A group handle's call sends the plan that made its groups. Reduced again, its groups
    store no call: that call with the new plan would reduce the read rows, not the groups."""
    handle_id = await _stored(_serve(monkeypatch, engine), ttl_s=120)
    reducer.rows = [(f'"group-{i:04d}"', i) for i in range(400)]
    grouped = _one(await _reduce(handle_id, {**_PLAN, "limit": 10_000}, chars=4_000))
    assert grouped.cut is not None and grouped.cut.next is not None
    group_id = grouped.cut.next.arguments["handle"]
    [head] = [p for p in held.of(group_id) if p["page"] == 0]
    assert "reduce" in json.loads(head["call"])
    regrouped = _one(await _reduce(group_id, {**_PLAN, "limit": 10_000}, chars=4_000))
    assert regrouped.handle is not None and regrouped.handle.id == group_id
    assert regrouped.cut is not None and regrouped.cut.next is not None
    again_id = regrouped.cut.next.arguments["handle"]
    assert [p["call"] for p in held.of(again_id) if p["page"] == 0] == [""]
    held.skew = timedelta(seconds=121)
    with pytest.raises(ValidationError) as expired:
        await _reduce(again_id)
    assert expired.value.extra["reason"] == "handle_expired"
    assert "next" not in expired.value.extra
    # The group handle itself still names the call that makes its groups again.
    with pytest.raises(ValidationError) as expired:
        await _reduce(group_id)
    assert expired.value.extra["next"]["arguments"]["calls"][0]["reduce"]["limit"] == 10_000


# ---- an audience


async def test_a_wider_plan_for_an_audience_reads_for_that_audience(
    held: MemoryHandles, reducer: Reducer, engine: RowsEngine, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The reduced handle is stored under the audience's principal set, so the `next` that
    asks for more groups names the audience: sent as it says, it answers the groups, and
    sent without the audience it answers as an unknown handle."""
    _serve(monkeypatch, engine)
    real_reach(monkeypatch)
    reducer.rows = [(f'"{s}"', 1) for s in "abcdef"]
    with auth_reach.bound(GROUP):
        c = _one(await _call(reduce={**_PLAN, "limit": 2}))
    assert c.cut is not None and c.cut.reason == "limit" and c.cut.next is not None
    assert c.cut.next.arguments["audience"] == "group:g"
    wider = LiveQueryInput(org="acme", **c.cut.next.arguments)
    with auth_reach.bound(GROUP):
        groups = _one(await query.handle_live_query(wider))
    assert (groups.status, groups.row_count, groups.truncated) == ("ok", 6, False)
    with auth_reach.bound(ALONE):
        alone = _one(await query.handle_live_query(wider))
    assert (alone.status, alone.reason) == ("not_found", "handle_not_found")


async def test_an_expired_handle_of_an_audience_names_the_call_for_that_audience(
    held: MemoryHandles, reducer: Reducer, engine: RowsEngine, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The call that makes an expired handle again names the audience the handle was read
    for, so the handle it makes is stored under the same principal set."""
    _serve(monkeypatch, engine)
    real_reach(monkeypatch)
    with auth_reach.bound(GROUP):
        c = _one(await _call(reduce=_PLAN))
    assert c.handle is not None
    [head] = [p for p in held.of(c.handle.id) if p["page"] == 0]
    held.skew = head["expires_at"] - utc_now() + timedelta(seconds=1)
    with auth_reach.bound(GROUP), pytest.raises(ValidationError) as expired:
        await _reduce(c.handle.id)
    extra = expired.value.extra
    assert extra["reason"] == "handle_expired"
    assert extra["next"]["arguments"]["audience"] == "group:g"
    assert extra["next"]["arguments"]["calls"][0]["op"] == "team/events/daily"

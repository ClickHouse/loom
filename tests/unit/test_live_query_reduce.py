"""`live.query` reductions: a call that sends `reduce` reads its source once, stores every
row as its handle and answers the groups reduced in Loom's store, under the input's
totals and handle; a reduction of a stored handle reads nothing upstream and answers an
unknown, foreign or out-of-reach handle as a page read does. A plan the operation's
columns refuse sends nothing; a result that cannot be stored is dropped, never reduced
here instead."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import timedelta
from typing import Any

import pytest

from server.core import read_envelope
from server.core.errors import OverloadedError, ValidationError
from server.core.read_envelope import ReplyBudget
from server.live.api.models import LiveCallIn, LiveCallResult, LiveQueryInput, LiveQueryOutput
from server.live.app import handles, query
from server.live.app.handles import HandleOrigin, HandleRows
from server.live.domain import digests, outcomes, receipts
from server.live.domain.reduce import Resolved
from server.live.store import handles as handles_store
from server.observability import audit
from server.operations.base import Role
from server.settings import settings
from tests.fixtures.live.clickhouse import ch_operation
from tests.fixtures.live.handles import MemoryHandles, RowsEngine, serve
from tests.fixtures.live.registrations import ScriptedReach, reach

_COLUMNS = (("id", "UInt64"), ("status", "String"))
_PLAN = {"group_by": ["status"], "aggregates": [{"fn": "count"}]}
_COUNTED = [('"a"', 2), ('"b"', 1)]


@dataclass
class Reducer:
    """`reduce_rows` answering the rows a test sets, at most one past the plan's limit,
    and recording each read; `fail` raises instead."""

    rows: list[tuple[Any, ...]] = field(default_factory=list)
    reads: list[dict[str, Any]] = field(default_factory=list)
    fail: BaseException | None = None

    async def __call__(self, resolved: Resolved, **kw: Any) -> list[tuple[Any, ...]]:
        self.reads.append({"resolved": resolved, **kw})
        if self.fail is not None:
            raise self.fail
        return self.rows[: resolved.limit + 1]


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
    return RoleReach(org=base.org, subject=subject, principal=base.principal, headless=False, **kw)


@pytest.fixture
def held(monkeypatch: pytest.MonkeyPatch) -> MemoryHandles:
    store = MemoryHandles().install(monkeypatch)
    monkeypatch.setattr(handles, "utc_now", store.now)
    return store


@pytest.fixture
def reducer(monkeypatch: pytest.MonkeyPatch) -> Reducer:
    r = Reducer(rows=list(_COUNTED))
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


async def _call(chars: int | None = None, **call: Any) -> LiveQueryOutput:
    request = LiveQueryInput(
        org="acme", calls=[LiveCallIn(op="team/events/daily", params={}, **call)]
    )
    if chars is None:
        return await query.handle_live_query(request)
    with read_envelope.bind_budget(ReplyBudget(chars=chars, bound_by="call")):
        return await query.handle_live_query(request)


async def _reduce(handle_id: str, plan: dict[str, Any] = _PLAN, **kw: Any) -> LiveQueryOutput:
    return await query.handle_live_query(
        LiveQueryInput(org="acme", handle=handle_id, reduce=plan, **kw)
    )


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
    assert '"reduce"' in groups[0]["call"]


async def test_an_inexact_input_reduces_to_partial(
    held: MemoryHandles, reducer: Reducer, engine: RowsEngine, monkeypatch: pytest.MonkeyPatch
) -> None:
    engine.max_bytes = 20  # the read stops at the third row's bytes
    _serve(monkeypatch, engine)
    c = _one(await _call(reduce=_PLAN))
    assert c.status == "partial" and c.truncated
    assert c.handle is not None
    assert c.rows_total is None and c.rows_total_at_least == c.handle.rows_total_at_least == 3
    assert sum(p["row_count"] for p in held.of(c.handle.id)) == 2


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
    c = _one(await _call(reduce=_PLAN))
    # The request waits 30 s, less its publication reserve; the source allows 60 s.
    assert reducer.reads[-1]["max_execution_s"] == 30
    assert reducer.reads[-1]["max_bytes"] == settings.live_result_max_bytes
    # A request with no time left still gives the statement a second.
    monkeypatch.setattr(settings, "live_query_deadline_s", 0.1)
    assert c.handle is not None
    await _reduce(c.handle.id)
    assert reducer.reads[-1]["max_execution_s"] == 1


# ---- a reduction of a stored handle


async def _stored(
    who: ScriptedReach, rows: int = 60, *, ttl_s: float = 900, audience: tuple[str, ...] = ()
) -> str:
    """The handle of `rows` rows of the operation, as a cut call stores it."""
    [ref] = await handles.store(
        "acme",
        [
            HandleRows(
                rows_by_namespace={"team": [[i, "a" if i % 3 else "b"] for i in range(rows)]},
                columns=_COLUMNS,
                origin=HandleOrigin(
                    source_id="src-team-events",
                    source_name="events",
                    op_address="team/events/daily",
                    audience=audience,
                    call={"op": "team/events/daily", "params": {}},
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

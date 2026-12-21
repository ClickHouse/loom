"""`live.query` resolves each call without a read upstream, runs the calls in parallel
through the broker and answers them in request order. An address in a namespace the caller
cannot read answers exactly as a missing one, close matches come only from namespaces the
caller reads, and a refused call says why in fixed words that name the parameter at fault."""

from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import pytest

from server.clients import upstream_draw
from server.core import read_envelope
from server.core.errors import ValidationError
from server.core.read_envelope import ReplyBudget
from server.live.api.models import LiveCallIn, LiveCallResult, LiveQueryInput
from server.live.app import broker, query, registrations
from server.live.domain import jsonrows
from server.live.domain.model import (
    EngineAnswer,
    Leg,
    LegContext,
    LegFailure,
    LegStats,
    Param,
    Registration,
    Spec,
)
from server.live.store import sources
from server.live.store import specs as spec_store
from server.live.store.specs import ActiveOp
from server.settings import settings
from tests.fixtures.live.clickhouse import ch_operation, clickhouse_registration
from tests.fixtures.live.registrations import ScriptedReach, reach

OP = ch_operation(
    params=(Param("service", "string", required=True), Param("limit", "int", min=1, max=100))
)
NOW = datetime(2026, 1, 1, tzinfo=UTC)


class TableEngine:
    """A runner that answers each leg a table after `delay_s`, or raises its scripted
    failure, drawing one call from the budget and reserving its rows' bytes."""

    def __init__(self, delay_s: float = 0.0) -> None:
        self.delay_s = delay_s
        self.failures: dict[str, LegFailure] = {}
        self.calls: list[Leg] = []
        self.reserved_during: int = 0

    async def __call__(self, leg: Leg, ctx: LegContext, /) -> EngineAnswer:
        await upstream_draw.draw()
        self.calls.append(leg)
        if self.delay_s:
            await asyncio.sleep(self.delay_s)
        if (failure := self.failures.get(leg.id)) is not None:
            raise failure
        assert leg.operation is not None
        builder = jsonrows.TableBuilder(
            leg.operation.columns,
            fields=leg.fields,
            max_bytes=1 << 20,
            max_rows=None,
            reserve=broker.reserve_result_bytes,
        )
        builder.add(["2026-01-01", 3])
        self.reserved_during = broker._RESULTS.reserved
        table = builder.build(exact=True)
        return EngineAnswer(
            table=table,
            bytes=builder.bytes,
            stats=LegStats(elapsed_ms=1, upstream_calls=1),
            as_of=NOW,
        )


@pytest.fixture
def engine() -> TableEngine:
    return TableEngine()


@pytest.fixture
def caller(monkeypatch: pytest.MonkeyPatch) -> ScriptedReach:
    who = reach(hidden=False)
    monkeypatch.setattr(query, "current_auth", lambda: None)
    monkeypatch.setattr(broker, "request_reach", lambda auth: who)
    return who


@dataclass
class Store:
    """The registrations the store holds, each with `OP` approved, and the heads read."""

    held: dict[tuple[str, str], Registration]
    read: list[tuple[str, str]] = field(default_factory=list)


@pytest.fixture
def store(monkeypatch: pytest.MonkeyPatch, engine: TableEngine) -> Store:
    pairs = (("team", "events"), ("team", "orders"), ("ops", "jobs"), ("hidden", "events"))
    held = Store({(ns, name): clickhouse_registration(name, namespace=ns) for ns, name in pairs})

    async def head(org: str, namespace: str, name: str, *, fresh: bool = False) -> Any:
        held.read.append((namespace, name))
        return held.held.get((namespace, name))

    async def active_spec(reg: Registration) -> Spec:
        return Spec(reg.active_spec, reg.namespace, reg.source_name, {OP.id: OP})

    async def no_namespaces(org: str, *, limit: int, ch: Any = None) -> list[str]:
        return []

    monkeypatch.setattr(registrations, "head", head)
    monkeypatch.setattr(registrations, "active_spec", active_spec)
    # No close matches unless a test lists namespaces.
    monkeypatch.setattr(sources, "ready_namespaces", no_namespaces)
    monkeypatch.setattr(
        query.engines,
        "adapter",
        lambda e: SimpleNamespace(runner=engine) if e == "clickhouse" else None,
    )
    return held


def _input(*calls: dict[str, Any], **kw: Any) -> LiveQueryInput:
    return LiveQueryInput(org="acme", calls=[LiveCallIn(**c) for c in calls], **kw)


def _call(op: str = "team/events/daily", **kw: Any) -> dict[str, Any]:
    return {"op": op, "params": {"service": "api"}} | kw


# ---- addresses


@pytest.mark.parametrize(
    ("address", "parsed"),
    [
        ("team/events/daily", ("team", "events", "daily")),
        ("team-a/web-logs/p99_latency", ("team-a", "web-logs", "p99_latency")),
        ("team/composite/weekly-report", ("team", "composite", "weekly-report")),
        ("team/events", None),
        ("/events/daily", None),
        ("team//daily", None),
        ("Team/events/daily", None),
        ("a/b/team/events/daily", None),
        ("team/Events/daily", None),
        ("team/events/Daily", None),
        ("team/events/daily-x", None),
        ("team/events/d", None),
    ],
)
def test_an_address_names_namespace_source_and_operation(
    address: str, parsed: tuple[str, str, str] | None
) -> None:
    assert query.parse_address(address) == parsed


# ---- running


async def test_calls_run_in_parallel_and_answer_in_request_order(
    caller: ScriptedReach, store: Store, engine: TableEngine
) -> None:
    engine.delay_s = 0.3
    addresses = [
        "team/events/daily",
        "ops/jobs/daily",
        "team/orders/daily",
        "team/events/daily",
        "ops/jobs/daily",
    ]
    started = time.monotonic()
    out = await query.handle_live_query(
        _input(
            *(_call(a, id=f"q{i}", params={"service": f"s{i}"}) for i, a in enumerate(addresses))
        )
    )
    assert time.monotonic() - started < 1.2
    assert [(c.id, c.op, c.status) for c in out.calls] == [
        (f"q{i}", a, "ok") for i, a in enumerate(addresses)
    ]
    first = out.calls[0]
    assert first.source is not None and (first.source.namespace, first.source.name) == (
        "team",
        "events",
    )
    assert first.columns == [("day", "Date"), ("n", "UInt64")]
    assert first.rows == [{"day": "2026-01-01", "n": 3}]
    assert (first.row_count, first.rows_total, first.truncated) == (1, 1, False)
    assert first.as_of == NOW and first.operation_digest
    assert out.request_id
    # One coverage leg per call, a repeated source told apart.
    assert out.coverage is not None and out.coverage.complete
    assert [leg.leg for leg in out.coverage.legs] == [
        "live:team/events",
        "live:ops/jobs",
        "live:team/orders",
        "live:team/events#2",
        "live:ops/jobs#2",
    ]
    # Every byte the rows reserved is given back once the request answered.
    assert engine.reserved_during > 0 and broker._RESULTS.reserved == 0


async def test_an_unreadable_namespace_answers_as_a_missing_one(
    caller: ScriptedReach, store: Store
) -> None:
    out = await query.handle_live_query(
        _input(_call("hidden/events/daily", id="a"), _call("team/nowhere/daily", id="a"))
    )
    hidden, missing = out.calls
    assert hidden.status == missing.status == "not_found"
    assert hidden.model_dump(exclude={"op", "rewrite"}) == missing.model_dump(
        exclude={"op", "rewrite"}
    )
    assert hidden.rewrite is not None and missing.rewrite is not None
    assert (
        hidden.rewrite["text"].replace("hidden/events", "team/nowhere") == missing.rewrite["text"]
    )
    assert hidden.rewrite["operations"] == missing.rewrite["operations"]
    # The hidden namespace's registration was never read.
    assert ("hidden", "events") not in store.read


async def test_close_matches_come_only_from_readable_namespaces(
    caller: ScriptedReach, store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    asked: list[list[str]] = []

    async def ready_namespaces(org: str, *, limit: int, ch: Any = None) -> list[str]:
        return ["hidden", "ops", "team"]

    async def ready_heads(org: str, namespaces: Any, *, limit: int, ch: Any = None) -> Any:
        asked.append(list(namespaces))
        rows = [
            {"namespace": ns, "source_name": name, "active_spec": "spec-1"}
            for ns, name in (("ops", "jobs"), ("team", "events"))
            if ns in namespaces
        ]
        return rows, len(rows) + 3

    async def active_operations(org: str, keys: Any, *, ch: Any = None) -> Any:
        return {(ns, name): (ActiveOp(OP, "ok"),) for ns, name, _ in keys}

    monkeypatch.setattr(sources, "ready_namespaces", ready_namespaces)
    monkeypatch.setattr(sources, "ready_heads", ready_heads)
    monkeypatch.setattr(spec_store, "active_operations", active_operations)
    out = await query.handle_live_query(_input(_call("team/events/dialy")))
    [call] = out.calls
    assert call.status == "not_found" and call.source is None
    assert asked == [["ops", "team"]]
    assert call.rewrite is not None
    matches = [m["op"] for m in call.rewrite["operations"]]
    assert matches[0] == "team/events/daily" and all(not m.startswith("hidden/") for m in matches)
    best = call.rewrite["operations"][0]
    assert best["example"] == {"op": "team/events/daily", "params": {"service": "api"}}
    assert {"name": "limit", "type": "int", "required": False} in best["params"]
    assert call.rewrite["text"].startswith("No operation team/events/dialy that you can read.")
    assert "Close matches: team/events/daily" in call.rewrite["text"]
    assert "3 more live sources you can read were not searched" in call.rewrite["text"]


async def test_a_wrongly_typed_parameter_is_refused_naming_it_and_nothing_runs(
    caller: ScriptedReach, store: Store, engine: TableEngine
) -> None:
    out = await query.handle_live_query(
        _input(_call(params={"service": "api", "limit": "10"}), _call(params={"nope": 1}))
    )
    wrong_type, unknown = out.calls
    assert (wrong_type.status, wrong_type.reason) == ("refused", "param_invalid")
    assert wrong_type.rewrite is not None
    assert (wrong_type.rewrite["param"], wrong_type.rewrite["value"]) == ("limit", "10")
    assert wrong_type.rewrite["schema"]["type"] == "int"
    assert "Send it as a JSON number" in wrong_type.rewrite["text"]
    assert wrong_type.source is not None
    assert unknown.rewrite is not None and unknown.rewrite["schema"] is None
    assert "it takes service, limit" in unknown.rewrite["text"]
    assert engine.calls == []


async def test_an_unknown_field_is_refused_naming_the_columns(
    caller: ScriptedReach, store: Store, engine: TableEngine
) -> None:
    out = await query.handle_live_query(_input(_call(fields=["n", "nope"])))
    [call] = out.calls
    assert (call.status, call.reason) == ("refused", "param_invalid")
    assert call.rewrite == {
        "param": "fields",
        "schema": {"columns": ["day", "n"]},
        "value": "nope",
        "text": "nope is not a column of this operation; it answers day, n.",
    }
    assert engine.calls == []


async def test_selected_fields_answer_in_their_order(caller: ScriptedReach, store: Store) -> None:
    out = await query.handle_live_query(_input(_call(fields=["n", "day", "n"])))
    [call] = out.calls
    assert call.columns == [("n", "UInt64"), ("day", "Date")]
    assert call.rows == [{"n": 3, "day": "2026-01-01"}]


async def test_more_calls_than_the_setting_allows_are_refused(
    caller: ScriptedReach, store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "live_query_max_calls", 2)
    with pytest.raises(ValidationError) as caught:
        await query.handle_live_query(_input(_call(), _call(), _call()))
    detail = caught.value.extra
    assert (detail["reason"], detail["setting"], detail["limit"]) == (
        "limit_exceeded",
        "live_query_max_calls",
        2,
    )


async def test_a_deadline_past_its_ceiling_is_lowered_and_named(
    caller: ScriptedReach, store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "live_query_deadline_max_s", 2.0)
    out = await query.handle_live_query(_input(_call(), deadline_ms=200_000))
    [applied] = out.applied
    assert (applied.field, applied.requested, applied.served, applied.setting) == (
        "deadline_ms",
        200_000,
        2_000,
        "live_query_deadline_max_s",
    )


async def test_an_unverifiable_reach_names_nothing_of_the_source(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    who = reach(unreadable=True)
    monkeypatch.setattr(query, "current_auth", lambda: None)
    monkeypatch.setattr(broker, "request_reach", lambda auth: who)
    out = await query.handle_live_query(_input(_call()))
    [call] = out.calls
    assert (call.status, call.reason, call.source) == ("unavailable", "reach_unverified", None)
    assert call.rewrite is not None and "could not verify" in call.rewrite["text"]


async def test_another_orgs_address_answers_as_missing(caller: ScriptedReach, store: Store) -> None:
    out = await query.handle_live_query(LiveQueryInput(org="globex", calls=[LiveCallIn(**_call())]))
    assert [c.status for c in out.calls] == ["not_found"]
    assert store.read == []


async def test_an_upstream_error_answers_fixed_words(
    caller: ScriptedReach, store: Store, engine: TableEngine
) -> None:
    engine.failures["c0"] = LegFailure(
        "unavailable",
        "upstream_error",
        detail={"class": "unknown_identifier", "identifier": "service"},
    )
    out = await query.handle_live_query(_input(_call()))
    [call] = out.calls
    assert (call.status, call.reason) == ("unavailable", "upstream_error")
    assert call.rewrite == {
        "class": "unknown_identifier",
        "identifier": "service",
        "text": "Live source events answered an error: unknown_identifier on service.",
    }
    assert call.rows is None and out.request_id


async def test_an_engine_this_build_does_not_run_is_registration_refused(
    caller: ScriptedReach, store: Store
) -> None:
    store.held[("team", "events")] = replace(store.held[("team", "events")], engine="postgres")
    out = await query.handle_live_query(_input(_call()))
    [call] = out.calls
    assert (call.status, call.reason) == ("unavailable", "registration_refused")
    assert call.source is not None and call.source.engine == "postgres"
    assert call.rewrite is not None and "Live source events is not serving" in call.rewrite["text"]


async def test_an_operation_outside_the_callers_audience_answers_as_missing(
    caller: ScriptedReach, store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    admins_only = replace(OP, audience=("role:admin",))

    async def active_spec(reg: Registration) -> Spec:
        return Spec(reg.active_spec, reg.namespace, reg.source_name, {OP.id: admins_only})

    async def admits(namespace: str, role: Any = None) -> bool:
        return role is None or role.name != "ADMIN"

    monkeypatch.setattr(registrations, "active_spec", active_spec)
    monkeypatch.setattr(caller, "admits", admits)
    out = await query.handle_live_query(_input(_call()))
    assert [c.status for c in out.calls] == ["not_found"]


async def test_coverage_names_one_leg_per_call(caller: ScriptedReach, store: Store) -> None:
    out = await query.handle_live_query(_input(_call(), _call(), _call("team/nowhere/daily")))
    assert out.coverage is not None
    legs = {leg.leg: leg.state for leg in out.coverage.legs}
    assert legs == {
        "live:team/events": "searched",
        "live:team/events#2": "searched",
        "live:team/nowhere/daily": "not_found",
    }
    assert not out.coverage.complete


# ---- routed calls


async def test_a_reserved_name_goes_to_its_router_under_the_calls_share(
    caller: ScriptedReach, store: Store, engine: TableEngine, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: list[tuple[str, str, str, int | None]] = []

    async def router(
        org: str, namespace: str, name: str, call: LiveCallIn, reach: Any, deadline: float
    ) -> LiveCallResult:
        seen.append((org, namespace, name, read_envelope.current_budget().chars))
        return LiveCallResult(id="router-own", op=call.op, status="ok", row_count=2)

    monkeypatch.setattr(query, "_ROUTERS", {"composite": router})
    with read_envelope.bind_budget(ReplyBudget(chars=20_000)):
        out = await query.handle_live_query(
            _input(_call("team/composite/weekly", id="w"), _call(id="e"))
        )
    assert [(c.id, c.status) for c in out.calls] == [("w", "ok"), ("e", "ok")]
    [(org, namespace, name, share)] = seen
    assert (org, namespace, name) == ("acme", "team", "weekly")
    assert share is not None and 0 < share < 10_000
    assert len(engine.calls) == 1


async def test_a_reserved_name_with_no_router_answers_as_missing(
    caller: ScriptedReach, store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(query, "_ROUTERS", {})
    out = await query.handle_live_query(_input(_call("team/composite/weekly")))
    assert [c.status for c in out.calls] == ["not_found"]


def test_a_router_is_registered_once_for_a_reserved_name(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(query, "_ROUTERS", {})

    async def router(*_: Any) -> LiveCallResult:
        raise AssertionError

    with pytest.raises(ValueError, match="not a reserved"):
        query.register_router("events", router)
    query.register_router("composite", router)
    with pytest.raises(ValueError, match="routed already"):
        query.register_router("composite", router)

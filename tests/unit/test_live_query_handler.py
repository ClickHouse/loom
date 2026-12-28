"""`live.query` resolves each call without a read upstream, runs the calls in parallel
through the broker and answers them in request order. An address in a namespace the caller
cannot read answers exactly as a missing one, and one in a namespace the caller reads and the
request's audience does not answers `skipped: audience`; close matches come only from
namespaces the caller reads (under an audience, only from namespaces the audience reads, and
only operations open to every reader), and a refused call says why in fixed words that name
the parameter at fault."""

from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest
from loom import WITHHELD_FOR_AUDIENCE
from loom.audience import asker_note

from server.auth import reach as auth_reach
from server.clients import upstream_draw
from server.code.domain import units
from server.core import ratelimit, read_envelope
from server.core.errors import ValidationError
from server.core.logging_config import request_id_var
from server.core.read_envelope import ReplyBudget
from server.live.api.models import (
    CallStatus,
    CompositePart,
    LiveCallEstimate,
    LiveCallIn,
    LiveCallResult,
    LiveQueryInput,
    LiveQueryOutput,
)
from server.live.app import broker, engines, query, registrations
from server.live.domain import digests, jsonrows, outcomes
from server.live.domain.leg_identity import PERSON_MODES
from server.live.domain.model import (
    CredentialMode,
    EngineAnswer,
    Estimate,
    Leg,
    LegContext,
    LegFailure,
    LegResult,
    LegStats,
    Param,
    Registration,
    SourceRow,
    Spec,
)
from server.live.store import sources
from server.live.store import specs as spec_store
from server.live.store.specs import ActiveOp
from server.observability import metrics
from server.settings import settings
from tests.fixtures.live.audience import ALONE, CLOSED, GROUP, real_reach
from tests.fixtures.live.audit import audit_rows, drained
from tests.fixtures.live.clickhouse import ch_operation, clickhouse_registration, source_row
from tests.fixtures.live.registrations import ScriptedReach, reach
from tests.unit import clickhouse_local

OP = ch_operation(
    params=(Param("service", "string", required=True), Param("limit", "int", min=1, max=100))
)
RECENT = ch_operation("recent", params=(Param("since", "datetime", required=True),))
WINDOW = replace(
    ch_operation(
        "errors",
        params=(
            Param("start", "datetime", required=True, pair="end", max_range_s=86_400),
            Param("end", "datetime", required=True, pair="start"),
            Param("service", "string", narrows=True),
        ),
    ),
    ingestion_lag_s=300.0,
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
        # When each leg's call started, and the reply budget each call ran under.
        self.started: dict[str, float] = {}
        self.budgets: list[int | None] = []
        # A leg's scripted answer, in place of its table.
        self.answers: dict[str, EngineAnswer] = {}

    async def __call__(self, leg: Leg, ctx: LegContext, /) -> EngineAnswer:
        await upstream_draw.draw()
        self.calls.append(leg)
        self.started[leg.id] = time.monotonic()
        self.budgets.append(read_envelope.current_budget().chars)
        if self.delay_s:
            await asyncio.sleep(self.delay_s)
        if (failure := self.failures.get(leg.id)) is not None:
            raise failure
        if (answer := self.answers.get(leg.id)) is not None:
            return answer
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
    """The registrations the store holds, each with `OP` approved, the heads read, and the
    stored rows a refusal's rewrite reads (none unless a test adds one)."""

    held: dict[tuple[str, str], Registration]
    read: list[tuple[str, str]] = field(default_factory=list)
    rows: dict[tuple[str, str], SourceRow] = field(default_factory=dict)


@pytest.fixture
def store(monkeypatch: pytest.MonkeyPatch, engine: TableEngine) -> Store:
    pairs = (("team", "events"), ("team", "orders"), ("ops", "jobs"), ("hidden", "events"))
    held = Store({(ns, name): clickhouse_registration(name, namespace=ns) for ns, name in pairs})

    async def head(org: str, namespace: str, name: str, *, fresh: bool = False) -> Any:
        held.read.append((namespace, name))
        return held.held.get((namespace, name))

    async def active_spec(reg: Registration) -> Spec:
        ops = {OP.id: OP, "recent": RECENT, "errors": WINDOW}
        return Spec(reg.active_spec, reg.namespace, reg.source_name, ops)

    async def no_namespaces(org: str, *, limit: int, ch: Any = None) -> list[str]:
        return []

    async def row(org: str, namespace: str, name: str, *, fresh: bool = False) -> Any:
        return held.rows.get((namespace, name))

    monkeypatch.setattr(registrations, "head", head)
    monkeypatch.setattr(registrations, "row", row)
    monkeypatch.setattr(registrations, "active_spec", active_spec)
    # No close matches unless a test lists namespaces.
    monkeypatch.setattr(sources, "ready_namespaces", no_namespaces)
    monkeypatch.setattr(
        query.engines,
        "adapter",
        lambda e: SimpleNamespace(runner=engine) if e == "clickhouse" else None,
    )
    return held


@dataclass
class Catalogue:
    """The ready registrations close matches come from, each with `OP` approved, the
    namespaces whose registrations were read, how many more there are past them, the
    credential mode of each registration `modes` names, `service` for every other, the
    engine of each `engines` names, `clickhouse` for every other, and the mode `OP` names
    itself in each registration `op_modes` names, none in every other."""

    heads: list[tuple[str, str]]
    unsearched: int = 0
    asked: list[list[str]] = field(default_factory=list)
    modes: dict[tuple[str, str], str] = field(default_factory=dict)
    engines: dict[tuple[str, str], str] = field(default_factory=dict)
    op_modes: dict[tuple[str, str], CredentialMode] = field(default_factory=dict)


@pytest.fixture
def catalogue(monkeypatch: pytest.MonkeyPatch, store: Store) -> Catalogue:
    held = Catalogue([("hidden", "events"), ("ops", "jobs"), ("team", "events")])

    async def ready_namespaces(org: str, *, limit: int, ch: Any = None) -> list[str]:
        return sorted({ns for ns, _ in held.heads})

    async def ready_heads(
        org: str,
        namespaces: Any,
        *,
        limit: int,
        skip_modes: Any = (),
        keep_engines: Any = (),
        ch: Any = None,
    ) -> Any:
        held.asked.append(list(namespaces))
        rows = [
            {"namespace": ns, "source_name": name, "active_spec": "spec-1"}
            for ns, name in held.heads
            if ns in namespaces
            and (
                held.modes.get((ns, name), "service") not in skip_modes
                or held.engines.get((ns, name), "clickhouse") in keep_engines
            )
        ]
        return rows, len(rows) + held.unsearched

    async def active_operations(org: str, keys: Any, *, ch: Any = None) -> Any:
        return {
            (ns, name): (
                ActiveOp(replace(OP, credential_mode=held.op_modes.get((ns, name))), "ok"),
            )
            for ns, name, _ in keys
        }

    monkeypatch.setattr(sources, "ready_namespaces", ready_namespaces)
    monkeypatch.setattr(sources, "ready_heads", ready_heads)
    monkeypatch.setattr(spec_store, "active_operations", active_operations)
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


@pytest.mark.parametrize("divisor", [None, 24])
async def test_five_calls_on_three_sources_answer_their_own_statuses(
    caller: ScriptedReach,
    store: Store,
    engine: TableEngine,
    monkeypatch: pytest.MonkeyPatch,
    divisor: int | None,
) -> None:
    """With 24 processes the org's share is its floor, 4: the fifth call waits for a
    slot, and still answers its own status."""
    if divisor is not None:
        monkeypatch.setattr(ratelimit, "effective_divisor", lambda *, shared: divisor)
        assert broker.org_cap() == 4
    engine.delay_s = 0.2
    engine.failures["c2"] = LegFailure("rate_limited", None, retry_after_s=5.0, breaker=False)
    engine.failures["c3"] = LegFailure(
        "unavailable", "upstream_error", detail={"class": "limit", "identifier": ""}
    )
    addresses = [
        "team/events/daily",
        "team/orders/daily",
        "ops/jobs/daily",
        "team/events/daily",
        "team/orders/daily",
    ]
    out = await query.handle_live_query(
        _input(*(_call(a, params={"service": f"s{i}"}) for i, a in enumerate(addresses)))
    )
    assert [(c.id, c.status, c.reason) for c in out.calls] == [
        ("c0", "ok", None),
        ("c1", "ok", None),
        ("c2", "rate_limited", None),
        ("c3", "unavailable", "upstream_error"),
        ("c4", "ok", None),
    ]
    assert out.calls[2].retry_after_s == 5.0
    first = min(engine.started.values())
    if divisor is None:
        assert max(engine.started.values()) - first < 0.05
    else:
        assert max(engine.started[f"c{i}"] for i in range(4)) - first < 0.05
        assert engine.started["c4"] - first >= 0.15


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
    caller: ScriptedReach, store: Store, catalogue: Catalogue
) -> None:
    catalogue.unsearched = 3
    out = await query.handle_live_query(_input(_call("team/events/dialy")))
    [call] = out.calls
    assert call.status == "not_found" and call.source is None
    assert catalogue.asked == [["ops", "team"]]
    assert call.rewrite is not None
    matches = [m["op"] for m in call.rewrite["operations"]]
    assert matches[0] == "team/events/daily" and all(not m.startswith("hidden/") for m in matches)
    best = call.rewrite["operations"][0]
    assert best["example"] == {"op": "team/events/daily", "params": {"service": "api"}}
    assert {"name": "limit", "type": "int", "required": False} in best["params"]
    assert call.rewrite["text"].startswith("No operation team/events/dialy that you can read.")
    assert "Close matches: team/events/daily" in call.rewrite["text"]
    assert "3 more live sources you can read were not searched" in call.rewrite["text"]


async def test_one_address_sent_twice_is_ranked_once(
    caller: ScriptedReach, store: Store, catalogue: Catalogue, monkeypatch: pytest.MonkeyPatch
) -> None:
    ranked: list[str] = []
    real = query._ranked

    async def counted(requested: str, found: Any) -> Any:
        ranked.append(requested)
        return await real(requested, found)

    monkeypatch.setattr(query, "_ranked", counted)
    out = await query.handle_live_query(
        _input(_call("team/evnts/daily"), _call("team/evnts/daily"), _call("ops/jbs/daily"))
    )
    assert [c.status for c in out.calls] == ["not_found"] * 3
    assert out.calls[0].rewrite == out.calls[1].rewrite
    assert ranked == ["team/evnts/daily", "ops/jbs/daily"]


async def test_only_the_first_addresses_of_a_request_are_ranked(
    caller: ScriptedReach, store: Store, catalogue: Catalogue, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(query, "_RANKINGS_MAX", 2)
    out = await query.handle_live_query(
        _input(*(_call(f"team/evnts{i}/daily") for i in range(3)), _call("team/evnts0/daily"))
    )
    first, second, past, again = out.calls
    assert first.rewrite is not None and first.rewrite["operations"]
    assert second.rewrite is not None and second.rewrite["operations"]
    assert past.rewrite == {
        "operations": [],
        "text": "No operation team/evnts2/daily that you can read.",
    }
    assert again.rewrite == first.rewrite


async def test_a_store_that_fails_under_close_matches_keeps_every_answer(
    caller: ScriptedReach,
    store: Store,
    catalogue: Catalogue,
    engine: TableEngine,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def failing(org: str, namespaces: Any, *, limit: int, **_: Any) -> Any:
        raise ConnectionError("store down")

    monkeypatch.setattr(sources, "ready_heads", failing)
    out = await query.handle_live_query(_input(_call(), _call("team/evnts/daily")))
    answered, missing = out.calls
    assert answered.status == "ok" and answered.row_count == 1
    assert (missing.status, missing.source) == ("not_found", None)
    assert missing.rewrite == {
        "operations": [],
        "text": "No operation team/evnts/daily that you can read.",
    }


def _sources(n: int, ops: int) -> list[Any]:
    return [
        (
            f"team/src{i}",
            [(f"team/src{i}/op{j}", replace(OP, id=f"op{j}", title=f"Op {j}")) for j in range(ops)],
        )
        for i in range(n)
    ]


async def test_past_the_ranked_bound_the_nearest_sources_are_ranked(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Over `_RANKED_OPS` operations, the sources whose address is nearest the requested
    one's are ranked, so a typo of the last source's operation still finds it."""
    monkeypatch.setattr(query, "_RANKED_OPS", 8)
    found = _sources(30, 4) + [("team/orders", [("team/orders/daily_totals", OP)])]
    ranked = await query._ranked("team/orders/daily_totls", found)
    assert ranked[0][0] == "team/orders/daily_totals"


async def test_alike_candidates_rank_in_their_order(monkeypatch: pytest.MonkeyPatch) -> None:
    """Of candidates equally alike, the earlier ranks first, and a later one never
    displaces it once the five are full."""
    found = _sources(1, 8)
    ranked = await query._ranked("team/src0/opx", found)
    assert [a for a, _ in ranked] == [f"team/src0/op{j}" for j in range(query.SUGGESTIONS_MAX)]


async def test_a_ranking_gives_the_event_loop_turns(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(query, "_YIELD_EVERY", 4)
    turns = 0

    async def ticker() -> None:
        nonlocal turns
        while True:
            turns += 1
            await asyncio.sleep(0)

    tick = asyncio.create_task(ticker())
    await asyncio.sleep(0)
    before = turns
    await query._ranked("team/src0/opx", _sources(4, 8))
    tick.cancel()
    assert turns - before >= 32 // 4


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


async def test_a_request_with_no_deadline_waits_the_default(
    caller: ScriptedReach, store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "live_query_deadline_s", 30.0)
    waits: list[float] = []
    real = broker.run

    async def run(legs: Any, deadline: float, reach: Any) -> Any:
        waits.append(deadline - time.monotonic())
        return await real(legs, deadline, reach)

    monkeypatch.setattr(broker, "run", run)
    out = await query.handle_live_query(_input(_call()))
    [wait] = waits
    assert 29.5 < wait <= 30 - query.PUBLICATION_RESERVE_S
    assert out.applied == []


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


async def test_an_unknown_identifier_names_the_schema_card_that_lists_it(
    caller: ScriptedReach, store: Store, engine: TableEngine
) -> None:
    """A name the target no longer knows, which a table held at the last check, points at
    that table's schema card."""
    store.rows[("team", "events")] = source_row(store.held[("team", "events")])
    engine.failures["c0"] = LegFailure(
        "unavailable",
        "upstream_error",
        detail={"class": "unknown_identifier", "identifier": "service"},
    )
    out = await query.handle_live_query(_input(_call()))
    [call] = out.calls
    assert call.rewrite == {
        "class": "unknown_identifier",
        "identifier": "service",
        "card": "live-card:events:db.events",
        "text": "service is not known to the source any more; the schema card "
        "live-card:events:db.events lists db.events as of the last check.",
    }


async def test_an_engine_this_build_does_not_run_is_registration_refused(
    caller: ScriptedReach, store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A build that predates the engine, serving beside one that registered it.
    monkeypatch.delitem(engines.ENGINES, "postgres")
    store.held[("team", "events")] = replace(store.held[("team", "events")], engine="postgres")
    out = await query.handle_live_query(_input(_call()))
    [call] = out.calls
    assert (call.status, call.reason) == ("unavailable", "registration_refused")
    assert call.source is not None and call.source.engine == "postgres"
    assert call.rewrite is not None and "Live source events is not serving" in call.rewrite["text"]


async def test_an_open_breaker_names_the_source_and_its_wait(
    caller: ScriptedReach, store: Store, engine: TableEngine
) -> None:
    breaker = broker._breaker(store.held[("team", "events")])
    for _ in range(settings.live_breaker_failures):
        breaker.record(False)
    out = await query.handle_live_query(_input(_call()))
    [call] = out.calls
    assert (call.status, call.reason) == ("unavailable", "breaker_open")
    assert call.retry_after_s is not None and call.retry_after_s > 0
    assert call.rewrite == {
        "text": (
            "Live source events is paused after repeated upstream failures; "
            f"retry after {call.retry_after_s:.0f} s."
        )
    }
    assert engine.calls == []


async def test_a_source_whose_checks_are_pending_is_not_serving(
    caller: ScriptedReach, store: Store, engine: TableEngine
) -> None:
    store.held[("team", "events")] = replace(store.held[("team", "events")], state="pending")
    out = await query.handle_live_query(_input(_call()))
    [call] = out.calls
    assert (call.status, call.reason) == ("unavailable", "registration_refused")
    assert call.rewrite == {"text": outcomes.REGISTRATION_REFUSED.format(name="events")}
    assert engine.calls == []


async def test_a_source_held_for_its_tier_is_not_serving(
    caller: ScriptedReach, store: Store, engine: TableEngine, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when an operation call reaches a source whose tier differs from the
    deployment's with no override for the pair, or answers without what to do."""
    monkeypatch.setattr(settings, "environment_tier", "staging")
    store.held[("team", "events")] = replace(store.held[("team", "events")], tier="production")
    out = await query.handle_live_query(_input(_call()))
    [call] = out.calls
    assert (call.status, call.reason) == ("unavailable", "tier_mismatch")
    assert call.rewrite == {"text": outcomes.TIER_MISMATCH.format(name="events")}
    assert engine.calls == []


def test_an_unreadable_key_says_how_to_fix_it() -> None:
    """An `obo` source whose sealed key cannot be read is fixed by a re-add, whose new key
    its upstream pins."""
    result = LegResult(
        id="live:events",
        namespace="team",
        registration_id="src-events",
        source_name="events",
        engine="clickhouse",
        operation_id="recent",
        credential_mode="obo",
        state="unavailable",
        reason="credential",
        rows=0,
        bytes=0,
        locators=(),
    )
    assert query._rewrite("events", result) == {
        "text": (
            "Live source events is not serving: its stored key could not be read. A "
            "namespace admin removes the source and adds it again, which makes a new key, "
            "then pins its new public key and its new audience upstream."
        )
    }


@pytest.mark.parametrize(
    ("op", "params", "text"),
    [
        (
            "team/events/recent",
            {"since": "-1h"},
            "Parameter since takes a time; the value sent does not fit. " + outcomes.TIME_FORMATS,
        ),
        (
            "team/events/recent",
            {},
            "Parameter since is required; it takes a time. " + outcomes.TIME_FORMATS,
        ),
        (
            "team/events/daily",
            {"service": "api", "limit": "10"},
            "Parameter limit takes an integer from 1 to 100; the value sent does not fit. "
            "Send it as a JSON number or boolean, not as a string.",
        ),
        (
            "team/events/daily",
            {"limit": 10},
            "Parameter service is required; it takes a string.",
        ),
    ],
)
async def test_a_refused_parameter_reads_its_fixed_sentence(
    caller: ScriptedReach, store: Store, op: str, params: dict[str, Any], text: str
) -> None:
    out = await query.handle_live_query(_input({"op": op, "params": params}))
    [call] = out.calls
    assert (call.status, call.reason) == ("refused", "param_invalid")
    assert call.rewrite is not None and call.rewrite["text"] == text


@pytest.mark.parametrize(
    ("type_", "low", "high", "kind"),
    [
        ("int", 0, 1_000_000, "an integer from 0 to 1000000"),
        ("int", 1, 2_147_483_647, "an integer from 1 to 2147483647"),
        ("float", 0.5, 2.25, "a number from 0.5 to 2.25"),
    ],
)
def test_a_bound_reads_as_the_caller_sends_it(
    type_: str, low: float, high: float, kind: str
) -> None:
    schema = {"type": type_, "min": float(low), "max": float(high)}
    text = outcomes.param_invalid_text("limit", schema, 5_000_000, ["limit"])
    assert text == f"Parameter limit takes {kind}; the value sent does not fit."


@pytest.mark.parametrize("namespace", ["team", "hidden"])
async def test_a_mistyped_address_names_close_matches_the_caller_reads(
    caller: ScriptedReach, store: Store, catalogue: Catalogue, namespace: str
) -> None:
    """The same sentence for a readable namespace and one the caller cannot read, with
    no match from the latter."""
    out = await query.handle_live_query(_input(_call(f"{namespace}/evnts/daily")))
    [call] = out.calls
    assert call.rewrite is not None
    assert call.rewrite["text"] == (
        f"No operation {namespace}/evnts/daily that you can read. "
        "Close matches: team/events/daily, ops/jobs/daily."
    )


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


# ---- an audience

ADMINS = replace(OP, id="daily_admins", audience=("role:admin",))


@pytest.fixture
def own_reach(monkeypatch: pytest.MonkeyPatch) -> None:
    real_reach(monkeypatch)


@pytest.mark.usefixtures("own_reach")
async def test_under_an_audience_a_call_where_only_the_caller_reads_is_skipped_for_it(
    store: Store, engine: TableEngine, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`ops` is the caller's and not the audience's. Fails when its call, or a composite
    call there, answers as an operation that does not exist, names its source, reads its
    registration or runs, when its coverage leg does not say the audience cut it, which
    leaves the asker no note that the audience was kept from live evidence, or when the
    request is counted in `loom.read.audience` as served rather than withheld. An
    operation that does not exist where both read, and a namespace the caller cannot read,
    still answer `not_found` alike."""
    ticks: list[str] = []
    monkeypatch.setattr(metrics, "record_read_audience", ticks.append)
    with auth_reach.bound(GROUP):
        out = await query.handle_live_query(
            _input(
                _call(id="in"),
                _call("ops/jobs/daily", id="cut"),
                {"op": "ops/composite/weekly", "id": "composite"},
                _call("team/nowhere/daily", id="missing"),
                _call(f"{CLOSED}/jobs/daily", id="closed"),
            )
        )
    assert ticks == ["withheld"]
    served, cut, composite, missing, closed = out.calls
    assert (served.status, served.row_count) == ("ok", 1)
    assert (cut.status, cut.reason, cut.source, cut.rewrite) == ("skipped", "audience", None, None)
    assert (composite.status, composite.reason, composite.parts) == ("skipped", "audience", None)
    assert missing.status == closed.status == "not_found"
    assert missing.model_dump(exclude={"id", "op", "rewrite"}) == closed.model_dump(
        exclude={"id", "op", "rewrite"}
    )
    assert missing.rewrite is not None and closed.rewrite is not None
    assert (
        closed.rewrite["text"].replace(f"{CLOSED}/jobs", "team/nowhere") == missing.rewrite["text"]
    )
    assert ("ops", "jobs") not in store.read and (CLOSED, "jobs") not in store.read
    assert [leg.id for leg in engine.calls] == ["in"]
    assert out.coverage is not None
    legs = {leg.leg: (leg.state, leg.reason) for leg in out.coverage.legs}
    assert legs["live:ops/jobs/daily"] == legs["live:ops/composite/weekly"]
    assert legs["live:ops/jobs/daily"] == ("skipped", "audience")
    assert legs[f"live:{CLOSED}/jobs/daily"] == ("not_found", "unknown_operation")
    assert not out.coverage.complete
    assert "ops" not in out.coverage.summary and "audience" not in out.coverage.withheld
    assert asker_note(out.model_dump(mode="json")) == WITHHELD_FOR_AUDIENCE


@pytest.mark.usefixtures("own_reach")
async def test_under_an_audience_an_ad_hoc_call_where_only_the_caller_reads_is_skipped(
    store: Store, engine: TableEngine, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when an ad hoc statement or query on a source of a namespace the audience
    does not read answers as a missing source, reads the source's row, or leaves out the
    `generated` mark and digest every ad hoc answer but `not_found` and `reach_unverified`
    carries, while one on a source of a namespace the caller cannot read still answers
    `not_found`."""
    rows: list[tuple[str, str]] = []

    async def row(org: str, namespace: str, name: str, *, fresh: bool = False) -> None:
        rows.append((namespace, name))

    monkeypatch.setattr(registrations, "row", row)
    with auth_reach.bound(GROUP):
        out = await query.handle_live_query(
            _input(
                {"source": "ops/jobs", "sql": "SELECT 1", "id": "cut"},
                {"source": "ops/jobs", "promql": "up", "id": "cut_promql"},
                {"source": f"{CLOSED}/jobs", "sql": "SELECT 1", "id": "closed"},
            )
        )
    cut, cut_promql, closed = out.calls
    for skipped, text in ((cut, "SELECT 1"), (cut_promql, "up")):
        assert (skipped.status, skipped.reason, skipped.source) == ("skipped", "audience", None)
        assert skipped.generated is True
        assert skipped.statement_digest == digests.statement_digest(text)
    assert (closed.status, closed.reason) == ("not_found", "unknown_operation")
    assert (closed.generated, closed.statement_digest) == (False, None)
    assert rows == [] and engine.calls == []


def _part(pid: str, kind: Any, status: CallStatus, reason: str | None = None) -> CompositePart:
    state = "searched" if status == "ok" else status
    leg = read_envelope.LegCoverage(leg=f"part:{pid}", state=state, reason=reason)
    coverage = read_envelope.present_coverage([leg], empty=True, view="summary")
    return CompositePart(id=pid, kind=kind, status=status, reason=reason, coverage=coverage)


async def _composite_reply(
    monkeypatch: pytest.MonkeyPatch, status: CallStatus, parts: list[CompositePart]
) -> LiveQueryOutput:
    """The reply, under a narrowing audience, to a call of a composite in a namespace both
    read that answers `status` with `parts`."""

    async def router(
        org: str, namespace: str, name: str, call: LiveCallIn, reach: Any, deadline: float
    ) -> LiveCallResult:
        return LiveCallResult(id="", op=call.op or "", status=status, parts=parts)

    monkeypatch.setattr(query, "_ROUTERS", {"composite": router})
    with auth_reach.bound(GROUP):
        return await query.handle_live_query(_input({"op": "team/composite/weekly"}))


@pytest.mark.usefixtures("own_reach")
@pytest.mark.parametrize(
    ("other", "status", "state"),
    [
        (_part("branches", "search", "ok"), "partial", "partial"),
        (_part("lines", "fetch", "skipped", "input_unavailable"), "unavailable", "skipped"),
    ],
)
async def test_under_an_audience_a_composite_call_with_a_part_cut_for_it_tells_the_asker(
    monkeypatch: pytest.MonkeyPatch, other: CompositePart, status: CallStatus, state: str
) -> None:
    """A composite in a namespace both read whose live part the audience alone cut answers
    `partial`, or `unavailable` when no other part answered. Fails when the call's leg in
    the reply's coverage gives no `audience` reason, so `asker_note` on the reply says
    nothing of the live evidence the audience withheld, when the summary names the leg, or
    when the call's own status changes."""
    parts = [_part("status", "live", "skipped", "audience"), other]
    out = await _composite_reply(monkeypatch, status, parts)
    [call] = out.calls
    assert (call.status, call.reason) == (status, None)
    assert out.coverage is not None
    legs = [(leg.leg, leg.state, leg.reason) for leg in out.coverage.legs]
    assert legs == [("live:team/composite/weekly", state, "audience")]
    assert not out.coverage.complete and "audience" not in out.coverage.withheld
    assert out.coverage.summary == read_envelope.ABSENCE_SENTENCE
    assert asker_note(out.model_dump(mode="json")) == WITHHELD_FOR_AUDIENCE


@pytest.mark.usefixtures("own_reach")
@pytest.mark.parametrize(
    ("others", "status", "summary"),
    [
        (
            [
                _part("branches", "search", "unavailable", "timeout"),
                _part("lines", "fetch", "skipped", "input_unavailable"),
            ],
            "unavailable",
            "Searched nothing. Not searched: live source team/composite/weekly (unavailable).",
        ),
        (
            [_part("branches", "search", "ok"), _part("errors", "live", "cut_off", "deadline")],
            "partial",
            "Partly searched: live source team/composite/weekly.",
        ),
    ],
)
async def test_under_an_audience_a_composite_call_with_a_part_that_failed_keeps_its_leg(
    monkeypatch: pytest.MonkeyPatch, others: list[CompositePart], status: CallStatus, summary: str
) -> None:
    """A composite whose live part the audience cut and whose other part failed on its own
    answers `unavailable`, or `partial` when a part answered. Fails when the call's leg in
    the reply's coverage reads the `audience` reason, which says the call was skipped on
    purpose and keeps the summary under that audience from naming the failure."""
    parts = [_part("status", "live", "skipped", "audience"), *others]
    out = await _composite_reply(monkeypatch, status, parts)
    assert out.coverage is not None
    legs = [(leg.leg, leg.state, leg.reason) for leg in out.coverage.legs]
    assert legs == [("live:team/composite/weekly", status, None)]
    assert out.coverage.summary == f"{summary} {read_envelope.ABSENCE_SENTENCE}"


@pytest.mark.usefixtures("own_reach")
async def test_an_audience_of_the_caller_alone_runs_the_call_it_would_skip(
    store: Store, engine: TableEngine
) -> None:
    """A person reading for themselves narrows nothing: the call in `ops` runs."""
    person = "sa:reader"
    own = auth_reach.Reach(
        org="acme", person=person, audience=auth_reach.Audience("user", person, f"user:{person}")
    )
    with auth_reach.bound(own):
        out = await query.handle_live_query(_input(_call("ops/jobs/daily")))
    assert [(c.status, c.row_count) for c in out.calls] == [("ok", 1)]
    assert out.coverage is not None and asker_note(out.model_dump(mode="json")) is None


@pytest.mark.usefixtures("own_reach")
async def test_under_an_audience_an_operation_kept_to_a_role_answers_as_missing(
    store: Store, engine: TableEngine, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The caller is an admin of `team`, but the audience reads it as a viewer and is no
    subject: an operation kept to admins answers as one that does not exist, and runs only
    for the caller alone."""

    async def active_spec(reg: Registration) -> Spec:
        admins_only = replace(OP, audience=("role:admin",))
        return Spec(reg.active_spec, reg.namespace, reg.source_name, {OP.id: admins_only})

    monkeypatch.setattr(registrations, "active_spec", active_spec)
    with auth_reach.bound(GROUP):
        out = await query.handle_live_query(_input(_call()))
    assert [c.status for c in out.calls] == ["not_found"]
    assert engine.calls == []
    with auth_reach.bound(ALONE):
        out = await query.handle_live_query(_input(_call()))
    assert [c.status for c in out.calls] == ["ok"]


@pytest.mark.usefixtures("own_reach")
async def test_under_an_audience_close_matches_list_no_operation_kept_to_a_role(
    store: Store, catalogue: Catalogue, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def active_operations(org: str, keys: Any, *, ch: Any = None) -> Any:
        both = (ActiveOp(OP, "ok"), ActiveOp(ADMINS, "ok"))
        return {(ns, name): both for ns, name, _ in keys}

    monkeypatch.setattr(spec_store, "active_operations", active_operations)

    async def matches(bound: auth_reach.Reach) -> list[str]:
        with auth_reach.bound(bound):
            out = await query.handle_live_query(_input(_call("team/events/dialy")))
        [call] = out.calls
        assert call.status == "not_found" and call.rewrite is not None
        return [m["op"] for m in call.rewrite["operations"]]

    assert await matches(GROUP) == ["team/events/daily"]
    assert "team/events/daily_admins" in await matches(ALONE)


@pytest.mark.parametrize("mode", ["connected", "obo"])
@pytest.mark.usefixtures("own_reach")
async def test_under_an_audience_close_matches_list_no_operation_of_a_persons_source(
    store: Store, catalogue: Catalogue, mode: str
) -> None:
    """Fails when the close matches of a call under an audience that narrows the read
    suggest an operation of a source that reads a person's account, whose every call there
    answers `skipped: audience`, or when those for the caller alone leave it out."""
    catalogue.heads.append(("team", "mail"))
    catalogue.modes[("team", "mail")] = mode

    async def matches(bound: auth_reach.Reach) -> list[str]:
        with auth_reach.bound(bound):
            out = await query.handle_live_query(_input(_call("team/mail/dialy")))
        [call] = out.calls
        assert call.status == "not_found" and call.rewrite is not None
        return [m["op"] for m in call.rewrite["operations"]]

    assert "team/mail/daily" not in await matches(GROUP)
    assert "team/events/daily" in await matches(GROUP)
    assert (await matches(ALONE))[0] == "team/mail/daily"


@pytest.mark.parametrize(
    ("registration_mode", "op_mode", "listed"),
    [("service", "connected", False), ("connected", "service", True)],
)
@pytest.mark.usefixtures("own_reach")
async def test_under_an_audience_close_matches_read_a_mapped_operation_by_its_own_mode(
    store: Store,
    catalogue: Catalogue,
    registration_mode: str,
    op_mode: CredentialMode,
    listed: bool,
) -> None:
    """Fails when the close matches of a call under an audience that narrows the read
    decide a mapped operation by its registration's credential mode: a `connected`
    operation of a `service` registration is suggested though every call of it answers
    `skipped: audience`, or a `service` operation of a `connected` one is left out."""
    catalogue.heads.append(("team", "mail"))
    catalogue.modes[("team", "mail")] = registration_mode
    catalogue.engines[("team", "mail")] = "mapped"
    catalogue.op_modes[("team", "mail")] = op_mode
    with auth_reach.bound(GROUP):
        out = await query.handle_live_query(_input(_call("team/mail/dialy")))
    [call] = out.calls
    assert call.status == "not_found" and call.rewrite is not None
    assert ("team/mail/daily" in [m["op"] for m in call.rewrite["operations"]]) == listed


@pytest.mark.skipif(clickhouse_local.CLICKHOUSE is None, reason="clickhouse binary not installed")
async def test_a_skipped_credential_mode_takes_no_place_under_the_heads_bound() -> None:
    """The ready heads' statement runs on ClickHouse over `loom.live_sources`. Fails when a
    registration of a skipped credential mode is read, takes a place under `limit` or is
    counted in the total, so it would crowd out a source the audience may call and count
    as one past the bound."""
    columns = (
        "org, namespace, source_name, version, source_id, engine, credential_mode, "
        "check_state, active_spec"
    )
    rows = ", ".join(
        f"('acme', 'team', '{name}', 1, 'id-{name}', '{engine}', '{mode}', 'ready', 'spec-1')"
        for name, engine, mode in (
            ("a_mail", "clickhouse", "connected"),
            ("b_box", "clickhouse", "obo"),
            ("c_events", "clickhouse", "service"),
            ("d_tickets", "mapped", "connected"),
        )
    )
    ch = clickhouse_local.LocalCH(
        clickhouse_local.ddl("live_sources"),
        f"INSERT INTO loom.live_sources ({columns}) VALUES {rows}",
    )
    skip = sorted(PERSON_MODES)
    heads, total = await sources.ready_heads("acme", ["team"], limit=1, skip_modes=skip, ch=ch)
    assert ([h["source_name"] for h in heads], total) == (["c_events"], 1)
    # An engine whose operations name their own mode keeps its registrations of any mode.
    heads, total = await sources.ready_heads(
        "acme", ["team"], limit=1, skip_modes=skip, keep_engines=["mapped"], ch=ch
    )
    assert ([h["source_name"] for h in heads], total) == (["c_events"], 2)
    heads, total = await sources.ready_heads("acme", ["team"], limit=1, ch=ch)
    assert ([h["source_name"] for h in heads], total) == (["a_mail"], 4)


@pytest.mark.usefixtures("own_reach")
async def test_under_an_audience_a_person_s_account_is_skipped_and_counted_in_coverage(
    store: Store, engine: TableEngine
) -> None:
    """A source that reads a person's account runs for that person alone, never for an
    audience: its call is `skipped` with `audience`, its leg keeps the answer incomplete,
    and the summary names nothing the audience was cut from."""
    mail = replace(clickhouse_registration("mail"), credential_mode="connected", owner="ana")
    store.held[("team", "mail")] = mail
    with auth_reach.bound(GROUP):
        out = await query.handle_live_query(_input(_call(), _call("team/mail/daily")))
    served, skipped = out.calls
    assert served.status == "ok"
    assert (skipped.status, skipped.reason, skipped.row_count) == ("skipped", "audience", 0)
    assert [leg.id for leg in engine.calls] == ["c0"]
    assert out.coverage is not None
    legs = {leg.leg: (leg.state, leg.reason) for leg in out.coverage.legs}
    assert legs["live:team/mail"] == ("skipped", "audience")
    assert not out.coverage.complete
    assert "mail" not in out.coverage.summary


@pytest.mark.usefixtures("own_reach")
async def test_for_the_caller_alone_the_same_calls_read_every_namespace_it_reads(
    store: Store, engine: TableEngine
) -> None:
    with auth_reach.bound(ALONE):
        out = await query.handle_live_query(_input(_call(), _call("ops/jobs/daily")))
    assert [c.status for c in out.calls] == ["ok", "ok"]


async def test_the_answer_names_the_legs_its_calls_served_for_their_receipts(
    caller: ScriptedReach, store: Store, engine: TableEngine
) -> None:
    """The read receipts of the answer are written from `_live_legs`: the leg of each call
    that answered rows, and none for a call whose leg failed or that ran no leg."""
    engine.failures["c1"] = LegFailure("rate_limited", None, retry_after_s=5.0, breaker=False)
    out = await query.handle_live_query(
        _input(_call(), _call("team/orders/daily"), _call("team/nowhere/daily"))
    )
    assert [c.status for c in out.calls] == ["ok", "rate_limited", "not_found"]
    served = [(leg.id, leg.namespace, leg.source_name, leg.rows) for leg in out._live_legs]
    assert served == [("c0", "team", "events", 1)]


# ---- routed calls


async def test_router_receives_org_and_its_call_id(
    caller: ScriptedReach, store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: list[tuple[str, str, str, str]] = []

    async def router(
        org: str, namespace: str, name: str, call: LiveCallIn, reach: Any, deadline: float
    ) -> LiveCallResult:
        seen.append((org, namespace, name, call.op))
        return LiveCallResult(id="", op=call.op, status="ok", row_count=2)

    monkeypatch.setattr(query, "_ROUTERS", {"composite": router})
    out = await query.handle_live_query(
        _input(_call(), _call(), _call("ops/composite/wk"), _call("ops/composite/mo", id="mine"))
    )
    assert seen == [
        ("acme", "ops", "wk", "ops/composite/wk"),
        ("acme", "ops", "mo", "ops/composite/mo"),
    ]
    assert [(c.id, c.status) for c in out.calls] == [
        ("c0", "ok"),
        ("c1", "ok"),
        ("c2", "ok"),
        ("mine", "ok"),
    ]


async def test_each_router_runs_under_its_share_of_the_reply_budget(
    caller: ScriptedReach, store: Store, engine: TableEngine, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The calls split what the reply's own fields leave, and the legs' budget is the
    request's."""
    shares: list[int | None] = []

    async def router(
        org: str, namespace: str, name: str, call: LiveCallIn, reach: Any, deadline: float
    ) -> LiveCallResult:
        shares.append(read_envelope.current_budget().chars)
        return LiveCallResult(id="", op=call.op, status="ok")

    monkeypatch.setattr(query, "_ROUTERS", {"composite": router})
    request = _input(_call(), _call("team/composite/aa"), _call(id="x"), _call("team/composite/bb"))
    token = request_id_var.set("req-share")
    try:
        with read_envelope.bind_budget(ReplyBudget(chars=10_000)):
            await query.handle_live_query(request)
        await query.handle_live_query(request)
    finally:
        request_id_var.reset(token)
    envelope = query._envelope_chars(
        "req-share", ["c0", "c1", "x", "c3"], request.calls, [], ReplyBudget(chars=10_000)
    )
    share = (10_000 - envelope) // 4
    assert 0 < share < 10_000 // 4
    assert shares == [share, share, None, None]
    assert engine.budgets == [10_000, 10_000, None, None]


@pytest.mark.parametrize("routed", [1, 4])
async def test_routed_only_reply_fits_the_budget(
    caller: ScriptedReach, store: Store, monkeypatch: pytest.MonkeyPatch, routed: int
) -> None:
    async def router(
        org: str, namespace: str, name: str, call: LiveCallIn, reach: Any, deadline: float
    ) -> LiveCallResult:
        share = read_envelope.current_budget().chars
        assert share is not None
        entry = LiveCallResult(id="", op=call.op, status="ok", rewrite={"text": ""})
        pad = share - units.reply_chars(entry.model_dump(mode="json"))
        entry = entry.model_copy(update={"rewrite": {"text": "x" * pad}})
        assert units.reply_chars(entry.model_dump(mode="json")) == share
        return entry

    monkeypatch.setattr(query, "_ROUTERS", {"composite": router})
    with read_envelope.bind_budget(ReplyBudget(chars=20_000)):
        out = await query.handle_live_query(
            _input(*(_call(f"team/composite/r{i}") for i in range(routed)))
        )
    assert [c.status for c in out.calls] == ["ok"] * routed
    assert units.reply_chars(out.model_dump(mode="json")) <= 20_000


async def test_routed_not_found_is_rendered_with_suggestions(
    caller: ScriptedReach, store: Store, catalogue: Catalogue, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A router's not_found is the one a missing registration answers, close matches
    from the caller's readable operations included."""

    async def router(
        org: str, namespace: str, name: str, call: LiveCallIn, reach: Any, deadline: float
    ) -> LiveCallResult:
        return query.not_found(call.id or "", call.op)

    request = _input(_call(), _call("team/composite/dialy"))
    monkeypatch.setattr(query, "_ROUTERS", {"composite": router})
    routed = (await query.handle_live_query(request)).calls[1]
    monkeypatch.setattr(query, "_ROUTERS", {})
    missing = (await query.handle_live_query(request)).calls[1]
    assert routed.model_dump(exclude={"id"}) == missing.model_dump(exclude={"id"})
    assert routed.status == "not_found" and routed.rewrite is not None
    matches = [m["op"] for m in routed.rewrite["operations"]]
    assert matches == ["team/events/daily", "ops/jobs/daily"]


class StoreDown(Exception):
    """A router's store that did not answer, which fails the whole request."""


async def test_raising_router_cancels_legs_and_returns_every_reserved_byte(
    caller: ScriptedReach, store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    rows = audit_rows(monkeypatch)
    reserved = asyncio.Event()
    cancelled: list[str] = []

    async def blocking(leg: Leg, ctx: LegContext, /) -> EngineAnswer:
        await upstream_draw.draw()
        assert broker.reserve_result_bytes(2 * jsonrows.RESERVE_CHUNK)
        reserved.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            cancelled.append(leg.id)
            raise
        raise AssertionError

    async def router(
        org: str, namespace: str, name: str, call: LiveCallIn, reach: Any, deadline: float
    ) -> LiveCallResult:
        await reserved.wait()
        raise StoreDown

    monkeypatch.setattr(query.engines, "adapter", lambda e: SimpleNamespace(runner=blocking))
    monkeypatch.setattr(query, "_ROUTERS", {"composite": router})
    with pytest.raises(StoreDown):
        await query.handle_live_query(_input(_call(), _call("team/composite/weekly")))
    assert cancelled == ["c0"]
    assert broker._RESULTS.reserved == 0
    await drained()
    [leg] = [r["subject"] for r in rows if r["event"] == "live.leg"]
    assert (leg["state"], leg["reason"]) == ("cut_off", "deadline")


async def test_a_raising_run_cancels_a_blocked_router(
    caller: ScriptedReach, store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    waiting = asyncio.Event()
    cancelled: list[str] = []

    async def router(
        org: str, namespace: str, name: str, call: LiveCallIn, reach: Any, deadline: float
    ) -> LiveCallResult:
        waiting.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            cancelled.append(call.op)
            raise
        raise AssertionError

    async def run(legs: Any, deadline: float, reach: Any) -> Any:
        await waiting.wait()
        raise StoreDown

    monkeypatch.setattr(broker, "run", run)
    monkeypatch.setattr(query, "_ROUTERS", {"composite": router})
    with pytest.raises(StoreDown):
        await query.handle_live_query(_input(_call(), _call("team/composite/weekly")))
    assert cancelled == ["team/composite/weekly"]


async def test_a_routed_call_reaches_its_router_only_in_a_namespace_the_caller_reads(
    caller: ScriptedReach, store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A router never judges whether the caller reads the namespace: one it cannot read
    answers as missing, and one whose reach could not be read as unverified."""
    seen: list[str] = []

    async def router(
        org: str, namespace: str, name: str, call: LiveCallIn, reach: Any, deadline: float
    ) -> LiveCallResult:
        seen.append(call.op)
        return LiveCallResult(id="", op=call.op, status="ok")

    monkeypatch.setattr(query, "_ROUTERS", {"composite": router})
    caller.verdicts.update(secret=False, flaky=None)
    out = await query.handle_live_query(
        _input(_call("secret/composite/wk"), _call("flaky/composite/wk"), _call("ops/composite/wk"))
    )
    assert [c.status for c in out.calls] == ["not_found", "unavailable", "ok"]
    assert out.calls[1].reason == "reach_unverified"
    assert seen == ["ops/composite/wk"]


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


# ---- windows and estimates


def _window(start: timedelta, end: timedelta) -> dict[str, Any]:
    """A call of the windowed operation from `start` to `end` before `NOW`."""
    params = {"start": (NOW - start).isoformat(), "end": (NOW - end).isoformat()}
    return _call("team/events/errors", params=params)


def _empty(op: Any) -> EngineAnswer:
    builder = jsonrows.TableBuilder(
        op.columns,
        fields=None,
        max_bytes=1 << 20,
        max_rows=None,
        reserve=broker.reserve_result_bytes,
    )
    return EngineAnswer(
        table=builder.build(exact=True), stats=LegStats(elapsed_ms=1, upstream_calls=2), as_of=NOW
    )


async def test_a_window_ending_inside_the_lag_is_provisional(
    caller: ScriptedReach, store: Store
) -> None:
    out = await query.handle_live_query(
        _input(
            _window(timedelta(hours=1), timedelta(0)),
            _window(timedelta(hours=2), timedelta(hours=1)),
            _call(),
        )
    )
    recent, earlier, unwindowed = out.calls
    assert (recent.provisional, recent.complete_through) == (True, NOW - timedelta(seconds=300))
    assert (earlier.provisional, earlier.complete_through) == (False, recent.complete_through)
    assert (unwindowed.provisional, unwindowed.complete_through) == (False, None)
    assert {c.hint for c in out.calls} == {None}


async def test_a_window_that_read_no_rows_carries_the_hint(
    caller: ScriptedReach, store: Store, engine: TableEngine
) -> None:
    engine.answers = {"c0": _empty(WINDOW), "c1": _empty(OP)}
    out = await query.handle_live_query(_input(_window(timedelta(hours=1), timedelta(0)), _call()))
    windowed, unwindowed = out.calls
    assert (windowed.status, windowed.row_count, windowed.hint) == ("ok", 0, outcomes.EMPTY_WINDOW)
    assert unwindowed.hint is None


async def test_a_range_wider_than_the_operation_reads_names_both_ends(
    caller: ScriptedReach, store: Store, engine: TableEngine
) -> None:
    out = await query.handle_live_query(_input(_window(timedelta(days=7), timedelta(0))))
    [call] = out.calls
    assert (call.status, call.reason) == ("refused", "required_filter_missing")
    assert call.rewrite == {
        "text": outcomes.range_text("start", "end", 86_400, 7 * 86_400),
        "params": ["start", "end"],
    }
    assert engine.calls == []


async def test_a_runners_refusal_keeps_its_rewrite_and_estimate(
    caller: ScriptedReach, store: Store, engine: TableEngine
) -> None:
    found = Estimate(5_000, 40, 3, 1_000, True, False)
    engine.answers["c0"] = EngineAnswer.refused(
        "estimate_over_budget",
        rewrite={"text": outcomes.estimate_text(5_000, 1_000, ["service"]), "params": ["service"]},
        estimate=found,
        stats=LegStats(elapsed_ms=0, upstream_calls=1),
    )
    [call] = (await query.handle_live_query(_input(_call()))).calls
    assert (call.status, call.reason) == ("refused", "estimate_over_budget")
    assert call.rewrite is not None and call.rewrite["params"] == ["service"]
    assert call.estimate == LiveCallEstimate(
        rows=5_000, marks=40, parts=3, ceiling=1_000, estimable=True
    )


async def test_an_estimate_only_call_answers_its_estimate_alone(
    caller: ScriptedReach, store: Store, engine: TableEngine
) -> None:
    engine.answers["c0"] = EngineAnswer.estimated(
        Estimate(None, None, None, 1_000, True, True), upstream_calls=1
    )
    [call] = (await query.handle_live_query(_input(_call(estimate_only=True)))).calls
    [leg] = engine.calls
    assert leg.estimate_only
    assert (call.status, call.rows, call.columns) == ("ok", None, None)
    assert call.estimate == LiveCallEstimate(ceiling=1_000, estimable=True, counts_withheld=True)


async def test_a_cut_statement_says_whether_its_stop_was_confirmed(
    caller: ScriptedReach, store: Store, engine: TableEngine
) -> None:
    engine.answers["c0"] = EngineAnswer(
        stats=LegStats(elapsed_ms=900, upstream_calls=2, cancel_confirmed=True),
        state="cut_off",
        reason="deadline",
    )
    [call] = (await query.handle_live_query(_input(_call()))).calls
    assert (call.status, call.reason) == ("cut_off", "deadline")
    assert call.stats is not None and call.stats.cancel_confirmed is True

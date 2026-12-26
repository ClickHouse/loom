"""The mapped runner sends one `live-op` call through the source worker per leg, under the
operation's own credential mode: a `service` or `none` call names the caller's principal
set, a `connected` or `obo` one the person's own account, and a leg with nobody to read as
sends nothing. It draws the operation's kind from the upstream budget before the call,
teaches the budget the answer, so a pause stops the next call before it is sent, and maps
every reply and refusal to a leg outcome."""

from __future__ import annotations

import copy
import json
import time
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from uuid import UUID, uuid4

import pytest

from server.auth import aliases
from server.clients import upstream_draw
from server.core.datetimes import naive_utc_now_ms
from server.knowledge.app import mcp_worker_pg_directory
from server.knowledge.app.mcp_worker_authority import CurrentConnection
from server.knowledge.app.mcp_worker_read import (
    LiveOpScope,
    WorkerLiveOpReply,
    WorkerReadRefused,
)
from server.knowledge.domain.entity_catalog import classify
from server.knowledge.domain.mcp_worker_source import ReaderConnection
from server.live.api.models import LiveCallIn
from server.live.app import broker, query, registrations
from server.live.app.engines import ENGINES
from server.live.app.engines import mapped as engine
from server.live.domain import mapped, spec
from server.live.domain.leg_identity import SERVICE, LegIdentity
from server.live.domain.model import (
    CredentialMode,
    Leg,
    LegContext,
    LegFailure,
    Limits,
    Operation,
    Registration,
    Spec,
)
from server.memory.domain.entity_kinds import PUT_ROWS_MAX
from tests.fixtures.live.clickhouse import source_row
from tests.fixtures.live.registrations import reach
from tests.unit.upstream_budget_fake import FakeBudgets

ROOT = Path(__file__).resolve().parents[2]
FIXTURE: dict[str, Any] = json.loads(
    (ROOT / "source_worker/tests/fixtures/live_op_digest.json").read_text()
)
WORKER = UUID("5b0c7f3e-2d1a-4c8e-9f60-0a1b2c3d4e5f")
PROFILE = "a" * 64
ACCOUNT_PROFILE = "b" * 64
CONNECTION = UUID("7d9e8f10-1111-4222-8333-944455566677")
REG = Registration(
    org="acme",
    namespace="team",
    source_name="status",
    source_id=str(uuid4()),
    engine="mapped",
    credential_mode="service",
    generation=2,
    limits=Limits(),
    active_spec="d" * 64,
)
COLUMNS = [
    {"name": "state", "type": "string"},
    {"name": "updated_at", "type": "datetime"},
    {"name": "incidents", "type": "integer"},
]


# The budget's own draw and report, which the `world` fixture replaces with recorders.
_DRAW, _OBSERVED = upstream_draw.draw, upstream_draw.observed


def _op(**changes: Any) -> Operation:
    raw = {**copy.deepcopy(FIXTURE["op"]), **changes}
    return spec.operation_of(spec.LiveOperationIn.model_validate(mapped.operation_form(raw)))


def _reply(**kw: Any) -> WorkerLiveOpReply:
    return WorkerLiveOpReply(request_id=uuid4(), **({"status": "ok"} | kw))


OK = _reply(columns=COLUMNS, rows=[["operational", "2026-12-17T12:00:00Z", 0]])


@dataclass
class Channel:
    """The source worker's route: each call's scope and parameters, and its scripted answer."""

    reply: WorkerLiveOpReply | WorkerReadRefused = OK
    events: list[Any] = field(default_factory=list)
    calls: list[tuple[LiveOpScope, dict[str, Any]]] = field(default_factory=list)
    current: list[bool] = field(default_factory=list)

    async def live_op(
        self, scope: LiveOpScope, params: dict[str, Any], *, require_current: Any
    ) -> WorkerLiveOpReply:
        self.events.append("call")
        self.calls.append((scope, params))
        self.current.append(await require_current())
        if isinstance(self.reply, WorkerReadRefused):
            raise self.reply
        return self.reply


@dataclass
class Routes:
    channel: Channel
    permitted: bool = True

    def get(self, worker_id: UUID) -> Channel | None:
        return self.channel if worker_id == WORKER else None

    def live_ops_permits(self, worker_id: UUID, org: str, digest: str) -> bool:
        return self.permitted and digest == PROFILE

    def permits(self, worker_id: UUID, org: str, digest: str, mode: str, *, team: bool) -> bool:
        return digest == ACCOUNT_PROFILE


@dataclass
class World:
    channel: Channel
    routes: Routes
    # Each person's account on the account profile: their connection's generation.
    accounts: dict[str, int] = field(default_factory=dict)
    looked_up: list[tuple[str, str | None]] = field(default_factory=list)
    observed: list[tuple[int, dict[str, str], str]] = field(default_factory=list)
    denied: upstream_draw.BudgetDenied | None = None


def _options(**changes: Any) -> str:
    return mapped.MappedOptions.model_validate(
        {
            "worker_id": str(WORKER),
            "profile_digest": PROFILE,
            "account_profile_digest": ACCOUNT_PROFILE,
        }
        | changes
    ).model_dump_json()


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> World:
    channel = Channel()
    w = World(channel, Routes(channel))
    row = SimpleNamespace(engine_json=_options())

    async def leg_row(reg: Registration) -> Any:
        return row

    async def head(org: str, ns: str, name: str) -> Any:
        return SimpleNamespace(source_id=REG.source_id, generation=REG.generation)

    async def active_account(
        org: str, ns: str, owner: str, worker_id: UUID, digest: str | None
    ) -> CurrentConnection | None:
        w.looked_up.append((owner, digest))
        generation = w.accounts.get(owner)
        if generation is None or digest is None:
            return None
        return CurrentConnection(
            ReaderConnection(owner, worker_id, CONNECTION, generation, digest), True
        )

    async def current_connection(
        org: str, ns: str, owner: str, worker_id: UUID, connection_id: UUID
    ) -> CurrentConnection | None:
        generation = w.accounts.get(owner)
        if generation is None:
            return None
        binding = ReaderConnection(owner, worker_id, connection_id, generation, ACCOUNT_PROFILE)
        return CurrentConnection(binding, True)

    async def draw(method_class: str = "default", **_: Any) -> None:
        w.channel.events.append(("draw", method_class))
        if w.denied is not None:
            raise w.denied

    async def observed(
        status: int, headers: dict[str, str], method_class: str = "default", **_: Any
    ) -> None:
        w.observed.append((status, dict(headers), method_class))

    monkeypatch.setattr(engine, "_routes", lambda: w.routes)
    monkeypatch.setattr(registrations, "leg_row", leg_row)
    monkeypatch.setattr(registrations, "head", head)
    monkeypatch.setattr(mcp_worker_pg_directory, "active_account", active_account)
    monkeypatch.setattr(mcp_worker_pg_directory, "current_connection", current_connection)
    monkeypatch.setattr(upstream_draw, "draw", draw)
    monkeypatch.setattr(upstream_draw, "observed", observed)
    monkeypatch.setattr(broker, "reserve_result_bytes", lambda n: True)
    w.row = row  # type: ignore[attr-defined]
    return w


def _leg(op: Operation | None = None, **kw: Any) -> Leg:
    return Leg(
        id="c0",
        registration=kw.pop("reg", REG),
        kind="op",
        runner=engine.run,
        operation=op or _op(),
        params=kw.pop("params", {"id": "api", "verbose": None}),
        named=True,
        **kw,
    )


def _ctx(identity: LegIdentity | None = SERVICE) -> LegContext:
    return LegContext(
        org="acme",
        request_id="req-1",
        index=0,
        deadline=time.monotonic() + 30,
        request_deadline=time.monotonic() + 31,
        principal="p-alice",
        traceparent="",
        nonce="0a1b2c3d",
        identity=identity,
    )


def _person(person: str = "alice@example.com", bot: str = "") -> LegIdentity:
    return LegIdentity(run=True, person=person, bot=bot)


def test_the_adapter() -> None:
    a = ENGINES["mapped"]
    assert a.runner is engine.run and a.check_spec is engine.check_spec
    assert a.modes == frozenset({"service", "connected", "obo", "none"})
    assert a.required == frozenset({"worker_id", "profile_digest"})
    assert {"host", "login", "credential", "objects"} <= a.refused


async def test_a_service_call_names_the_callers_principal(world: World) -> None:
    out = await engine.run(_leg(), _ctx())
    [(scope, params)] = world.channel.calls
    assert scope == LiveOpScope(
        worker_id=WORKER,
        org="acme",
        namespace="team",
        registration_id=UUID(REG.source_id),
        profile_digest=PROFILE,
        requester="p-alice",
        op="service_status",
        op_sha256=FIXTURE["sha256"],
        credential_mode="service",
    )
    # An optional parameter left out is sent as absent.
    assert params == {"id": "api"}
    assert world.looked_up == []
    # The budget is drawn by the operation's kind before the call, and learns the answer.
    assert world.channel.events == [("draw", "get"), "call"]
    assert world.observed == [(200, {}, "get")]
    # The registration had not moved when the reply came.
    assert world.channel.current == [True]
    assert (out.state, out.reason, out.unplaceable) == ("searched", None, 0)
    assert out.table is not None
    assert out.table.rows == (("operational", "2026-12-17T12:00:00Z", 0),)
    assert out.table.total_exact is True
    assert out.stats is not None and out.stats.upstream_calls == 1
    assert out.items == ()


async def test_a_none_operation_under_a_person_registration_reads_as_the_service(
    world: World,
) -> None:
    reg = replace(REG, credential_mode="connected")
    await engine.run(_leg(_op(credential_mode="none"), reg=reg), _ctx())
    [(scope, _)] = world.channel.calls
    assert (scope.credential_mode, scope.requester, scope.account) == ("none", "p-alice", None)


@pytest.mark.parametrize("mode", ["connected", "obo"])
async def test_a_person_operation_reads_the_persons_own_account(
    world: World, mode: CredentialMode
) -> None:
    world.accounts["alice@example.com"] = 4
    identity = _person(bot="bot:helper" if mode == "obo" else "")
    out = await engine.run(_leg(_op(credential_mode=mode)), _ctx(identity))
    [(scope, _)] = world.channel.calls
    assert scope.credential_mode == mode and scope.requester == "alice@example.com"
    assert scope.account is not None
    assert (
        scope.account.requester,
        scope.account.connection_id,
        scope.account.connection_generation,
        scope.account.profile_digest,
    ) == ("alice@example.com", CONNECTION, 4, ACCOUNT_PROFILE)
    assert scope.actor == ("bot:helper" if mode == "obo" else None)
    assert world.looked_up == [("alice@example.com", ACCOUNT_PROFILE)]
    assert world.channel.current == [True]
    assert out.state == "searched"


async def test_the_runner_reads_the_account_under_the_handle_it_is_given(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The broker names the person by login handle, once for the request; the runner
    # reads their account under it and never asks the directory.
    async def canonical_subject(org: str, subject: str, **kw: Any) -> str:
        raise AssertionError("the runner read the directory")

    monkeypatch.setattr(aliases, "canonical_subject", canonical_subject)
    world.accounts["alice"] = 2
    await engine.run(_leg(_op(credential_mode="connected")), _ctx(_person("alice")))
    [(scope, _)] = world.channel.calls
    assert scope.requester == "alice"
    assert scope.account is not None and scope.account.requester == "alice"
    assert world.looked_up == [("alice", ACCOUNT_PROFILE)]


async def test_the_answer_names_the_operations_own_mode(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A `connected` operation of a `service` source answers under `connected`, as its
    # grant, its leg and its audit row do.
    op = _op(credential_mode="connected")

    async def head(org: str, ns: str, name: str) -> Registration:
        return REG

    async def active_spec(reg: Registration) -> Spec:
        return Spec(REG.active_spec, REG.namespace, REG.source_name, {op.id: op})

    monkeypatch.setattr(registrations, "head", head)
    monkeypatch.setattr(registrations, "active_spec", active_spec)
    call = LiveCallIn(op=f"team/status/{op.id}", params={"id": "api"})
    plan = await query.resolve("acme", call, "c0", reach(), None)
    assert isinstance(plan, query._Planned)
    assert (plan.source.credential_mode, plan.leg.registration.credential_mode) == (
        "connected",
        "service",
    )


async def test_a_connected_call_names_no_bot(world: World) -> None:
    world.accounts["alice@example.com"] = 1
    await engine.run(_leg(_op(credential_mode="connected")), _ctx(_person(bot="bot:helper")))
    [(scope, _)] = world.channel.calls
    assert scope.actor is None


@pytest.mark.parametrize(
    "identity",
    [
        None,
        LegIdentity(run=False, reason="identity"),
        LegIdentity(run=True),
        _person(),
    ],
    ids=["no-identity", "refused", "no-person", "no-account"],
)
async def test_a_person_leg_without_an_account_sends_nothing(
    world: World, identity: LegIdentity | None
) -> None:
    out = await engine.run(_leg(_op(credential_mode="connected")), _ctx(identity))
    assert (out.state, out.reason) == ("skipped", "identity")
    assert out.stats is not None and out.stats.upstream_calls == 0
    assert world.channel.events == [] and world.observed == []


async def test_a_service_leg_without_an_identity_sends_nothing(world: World) -> None:
    out = await engine.run(_leg(), _ctx(None))
    assert (out.state, out.reason) == ("skipped", "identity")
    assert world.channel.events == []


async def test_an_account_moved_since_the_grant_is_not_current(world: World) -> None:
    world.accounts["alice@example.com"] = 4

    async def live_op(scope: LiveOpScope, params: Any, *, require_current: Any) -> Any:
        world.accounts["alice@example.com"] = 5
        world.channel.current.append(await require_current())
        return OK

    world.channel.live_op = live_op  # type: ignore[method-assign]
    await engine.run(_leg(_op(credential_mode="connected")), _ctx(_person()))
    assert world.channel.current == [False]


async def test_an_estimate_sends_nothing(world: World) -> None:
    out = await engine.run(_leg(estimate_only=True), _ctx())
    assert out.estimate is not None and out.stats is not None
    assert out.stats.upstream_calls == 0
    assert world.channel.events == []


@pytest.mark.parametrize(
    ("change", "options"),
    [({"permitted": False}, {}), ({}, {"worker_id": str(uuid4())})],
    ids=["profile-not-approved", "unknown-worker"],
)
async def test_an_unconfigured_route_sends_nothing(
    world: World, change: dict[str, Any], options: dict[str, Any]
) -> None:
    for k, v in change.items():
        setattr(world.routes, k, v)
    world.row.engine_json = _options(**options)  # type: ignore[attr-defined]
    out = await engine.run(_leg(), _ctx())
    assert (out.state, out.reason) == ("unavailable", "upstream_error")
    assert out.stats is not None and out.stats.upstream_calls == 0
    assert world.channel.events == []


async def test_a_refused_budget_sends_nothing(world: World) -> None:
    world.denied = upstream_draw.BudgetDenied(12.0, datetime.now(UTC), "rate")  # type: ignore[arg-type]
    with pytest.raises(LegFailure) as e:
        await engine.run(_leg(), _ctx())
    assert (e.value.state, e.value.retry_after_s, e.value.breaker) == ("rate_limited", 12.0, False)
    assert world.channel.calls == []


async def test_mapped_rate_limited_pauses_the_next_call(
    world: World, upstream_budgets: FakeBudgets, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The deployment's one budget store, in memory, instead of the recorders.
    monkeypatch.setattr(upstream_draw, "draw", _DRAW)
    monkeypatch.setattr(upstream_draw, "observed", _OBSERVED)
    world.channel.reply = _reply(status="rate_limited", retry_after_s=30)
    reg = replace(REG, check_ok_at=naive_utc_now_ms())
    [limited] = await broker.run([_leg(reg=reg)], time.monotonic() + 5, reach())
    assert (limited.state, limited.retry_after_s) == ("rate_limited", 30)
    assert len(world.channel.calls) == 1
    # Another process, inside the pause: its leg reads `rate_limited` at the draw.
    monkeypatch.setattr(broker, "_CAPS", broker._Caps())
    world.channel.reply = OK
    [held] = await broker.run([_leg(reg=reg)], time.monotonic() + 5, reach(subject="b@x.example"))
    assert held.state == "rate_limited" and held.retry_after_s == 30
    assert held.stats is not None and held.stats.upstream_calls == 0
    assert len(world.channel.calls) == 1
    upstream_budgets.advance(30)
    [answered] = await broker.run([_leg(reg=reg)], time.monotonic() + 5, reach())
    assert answered.state == "searched" and len(world.channel.calls) == 2


async def test_an_upstream_rate_limit_teaches_the_budget(world: World) -> None:
    world.channel.reply = _reply(
        status="rate_limited", retry_after_s=29.2, rate={"x-ratelimit-remaining": "0"}
    )
    with pytest.raises(LegFailure) as e:
        await engine.run(_leg(), _ctx())
    assert (e.value.state, e.value.retry_after_s, e.value.breaker) == ("rate_limited", 29.2, False)
    assert world.observed == [(429, {"x-ratelimit-remaining": "0", "retry-after": "30"}, "get")]


@pytest.mark.parametrize(
    ("refusal", "mode", "expected", "calls"),
    [
        (
            WorkerReadRefused("denied", upstream_access=True),
            "service",
            ("unavailable", "upstream_error", "access_denied"),
            1,
        ),
        (
            WorkerReadRefused("denied"),
            "service",
            ("unavailable", "upstream_error", "access_denied"),
            0,
        ),
        (
            WorkerReadRefused("reconnect"),
            "service",
            ("unavailable", "upstream_error", "access_denied"),
            0,
        ),
        (WorkerReadRefused("reconnect"), "connected", ("skipped", "identity", None), 0),
        (WorkerReadRefused("overloaded"), "service", ("skipped", "budget", None), 0),
        (WorkerReadRefused("timeout"), "service", ("cut_off", "deadline", None), 1),
        (
            WorkerReadRefused("unsupported"),
            "service",
            ("unavailable", "upstream_error", "limit"),
            0,
        ),
    ],
)
async def test_a_worker_refusal_is_a_leg_outcome(
    world: World,
    refusal: WorkerReadRefused,
    mode: CredentialMode,
    expected: tuple[str, str, str | None],
    calls: int,
) -> None:
    world.accounts["alice@example.com"] = 1
    world.channel.reply = refusal
    out = await engine.run(_leg(_op(credential_mode=mode)), _ctx(_person()))
    assert (out.state, out.reason, out.detail.get("class")) == expected
    # Only a timeout and the upstream's own denial may have reached the upstream.
    assert out.stats is not None and out.stats.upstream_calls == calls
    # A refused call taught the budget nothing.
    assert world.observed == []


async def test_an_unavailable_worker_is_retried_once(world: World) -> None:
    world.channel.reply = WorkerReadRefused("unavailable")
    with pytest.raises(LegFailure) as e:
        await engine.run(_leg(), _ctx())
    assert (e.value.state, e.value.reason, e.value.transient) == (
        "unavailable",
        "upstream_error",
        True,
    )


@pytest.mark.parametrize(
    ("reply", "expected"),
    [
        (_reply(status="cut_off", reason="bytes"), ("cut_off", "bytes")),
        (_reply(status="refused", reason="mapping_changed"), ("refused", "mapping_changed")),
        (
            _reply(status="refused", reason="param_invalid", parameter="id"),
            ("refused", "param_invalid"),
        ),
    ],
)
async def test_a_reply_without_rows(
    world: World, reply: WorkerLiveOpReply, expected: tuple[str, str]
) -> None:
    world.channel.reply = reply
    out = await engine.run(_leg(), _ctx())
    assert (out.state, out.reason) == expected
    assert world.observed == []
    # The call was sent: its time and call reach the audit like any answer's.
    assert out.stats is not None and out.stats.upstream_calls == 1
    if out.reason == "mapping_changed":
        assert out.rewrite is not None
        assert "Operation service_status of live source status" in out.rewrite["text"]
    if out.reason == "param_invalid":
        assert out.rewrite is not None and out.rewrite["param"] == "id"
        assert out.rewrite["value"] == "api"


async def test_golden_parameters_that_no_longer_bind_fail_the_check_unsent(
    world: World,
) -> None:
    op = replace(_op(), golden_params={"region": "eu"})
    row = source_row(REG, engine="mapped", engine_json=_options())
    golden = await engine.check_spec(
        row,
        Spec(REG.active_spec, REG.namespace, REG.source_name, {op.id: op}),
        deadline=time.monotonic() + 5,
        principal="p-alice",
    )
    assert (golden.code, golden.ok, golden.detail, golden.operation) == (
        "golden",
        False,
        "golden_params_invalid",
        op.id,
    )
    assert world.channel.calls == []


async def test_an_unavailable_upstream_is_transient(world: World) -> None:
    world.channel.reply = _reply(status="unavailable", reason="upstream_error")
    with pytest.raises(LegFailure) as e:
        await engine.run(_leg(), _ctx())
    assert e.value.transient is True


async def test_columns_that_differ_from_the_spec_answer_no_rows(world: World) -> None:
    world.channel.reply = _reply(columns=[{"name": "state", "type": "string"}], rows=[["ok"]])
    out = await engine.run(_leg(), _ctx())
    assert (out.state, out.reason, out.detail["class"]) == (
        "unavailable",
        "upstream_error",
        "columns_mismatch",
    )
    assert out.table is None


async def test_rows_outside_the_placement_values_are_withheld(world: World) -> None:
    op = _op(
        kind="query",
        parameters={"type": "object", "properties": {}},
        golden={},
        columns=[
            {"name": "key", "path": "$.key"},
            {"name": "summary", "path": "$.summary"},
            {"name": "team", "path": "$.team"},
        ],
        item={"id": "key", "title": "summary", "placement": "team"},
    )
    world.row.engine_json = _options(placement_values=["team-a"])  # type: ignore[attr-defined]
    world.channel.reply = _reply(
        columns=[
            {"name": "key", "type": "string"},
            {"name": "summary", "type": "string"},
            {"name": "team", "type": "string"},
        ],
        rows=[["T-1", "Login fails", "team-a"], ["T-2", "Other team", "team-b"]],
        truncated=True,
    )
    out = await engine.run(_leg(op, params={}), _ctx())
    assert out.unplaceable == 1
    assert out.table is not None and out.table.rows == (("T-1", "Login fails", "team-a"),)
    # The worker cut the rows: the table is not the whole answer.
    assert out.table.total_exact is False
    assert [(i.id, i.title, i.locator) for i in out.items] == [
        ("T-1", "Login fails", "live:team/status/service_status/T-1")
    ]


async def test_a_catalogue_run_reads_no_further_than_the_operations_own_row_bound(
    world: World,
) -> None:
    """Fails when an entity catalogue's run that the source worker cut at the operation's
    own `max_rows` reads as a whole catalogue, or as one cut at the run's row bound of
    `PUT_ROWS_MAX` rows, which it never reached: its card would name the wrong bound."""
    world.channel.reply = _reply(
        columns=COLUMNS, rows=[["operational", "2026-12-17T12:00:00Z", 0]], truncated=True
    )
    leg = _leg(params={}, max_rows=PUT_ROWS_MAX, fields=("state",))
    out = await engine.run(leg, _ctx())
    assert out.state == "searched" and out.table is not None
    assert out.table.rows == (("operational",),) and out.table.total_exact is False
    result = broker._ended(leg, time.monotonic(), out.state, out.reason, answer=out, calls=1)
    assert classify(result) == "operation_cap"
    # The whole answer within the operation's bound is a whole catalogue.
    world.channel.reply = OK
    whole = await engine.run(leg, _ctx())
    assert classify(broker._ended(leg, time.monotonic(), whole.state, None, answer=whole)) == ""

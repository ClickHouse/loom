"""A fresh read of an entity runs the live operation its kind binds, once, with the
entity's key: under the caller's live reach, checked before the registry is read; never
from the cache; with the entity's address naming the item in the leg's audit row; and
until the deadline it is given. Each way the leg ends maps onto what the fetch answers
and onto its coverage leg. A record whose kind binds nothing, a binding whose source or
operation is gone or refuses the key, and a reach that refuses the namespace run
nothing."""

from __future__ import annotations

import dataclasses
from collections.abc import Sequence
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest

from server.auth import authz, delegation, tenancy
from server.auth import reach as auth_reach
from server.core.fresh import Fresh
from server.core.read_envelope import LEG_CHARS, LegCoverage, LegState
from server.knowledge.app import entity_fresh
from server.live.app import broker, engines, registrations
from server.live.app.reach import LiveReach
from server.live.domain.model import (
    JsonValue,
    Leg,
    LegResult,
    LegStats,
    Operation,
    Param,
    Registration,
    ResultTable,
    Spec,
)
from server.memory.app.entity_read import Served
from server.memory.domain.entity_kinds import LiveCall
from server.operations.base import Role
from tests.unit.principals import acting_as, principal
from tests.unit.test_entity_read import _record as _stored

ORG, NS = "acme", "cat"
ADDRESS = "entity:instance/abc"
CALL = LiveCall("inventory", "instance_by_id", {"id": "abc"})
LEG = "live:cat/inventory"
READ_AT = datetime(2026, 3, 1, 12, tzinfo=UTC)
DEADLINE = 1234.5
COLUMNS = (("id", "String"), ("status", "String"))
ROWS: tuple[tuple[JsonValue, ...], ...] = (("abc", "running"), ("abc", "draining"))
OP = Operation(
    id="instance_by_id",
    kind="query",
    title="Instance",
    description="One instance by id.",
    params=(Param("id", "string", required=True),),
    columns=COLUMNS,
)
REG = Registration(
    org=ORG,
    namespace=NS,
    source_name="inventory",
    source_id="src-1",
    engine="clickhouse",
    credential_mode="service",
    generation=1,
    active_spec="d1",
)


def _served(live: LiveCall | None = CALL) -> Served:
    return Served(_stored(NS, "abc", kind="instance", origin="catalog:inventory/instances"), live)


def _reach(admitted: bool | None = True, *, org: str = ORG) -> LiveReach:
    reach = LiveReach(org=org, subject="ada", principal="p-ada")
    reach.admits = AsyncMock(return_value=admitted)  # type: ignore[method-assign]
    return reach


def _ended(leg: Leg, state: str, reason: str | None = None, **fields: Any) -> LegResult:
    return dataclasses.replace(
        broker.not_run(leg, state, reason),  # type: ignore[arg-type]
        stats=LegStats(elapsed_ms=40, upstream_calls=1),
        **fields,
    )


def _table(
    rows: Sequence[tuple[JsonValue, ...]] = ROWS, *, total: int | None = None
) -> ResultTable:
    return ResultTable(
        columns=COLUMNS,
        rows=tuple(rows),
        total=len(rows) if total is None else total,
        total_exact=True,
    )


class Registry:
    """The registry the leg is built from, and every read of it."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.reg: Registration | None = REG
        self.ops: dict[str, Operation] = {OP.id: OP}
        self.heads: list[tuple[str, str, str]] = []
        self.fails = False
        monkeypatch.setattr(registrations, "head", self.head)
        monkeypatch.setattr(registrations, "active_spec", self.active_spec)
        monkeypatch.setattr(engines, "adapter", lambda engine: SimpleNamespace(runner=_never))

    async def head(self, org: str, namespace: str, name: str, **_: Any) -> Registration | None:
        self.heads.append((org, namespace, name))
        if self.fails:
            raise ConnectionError("store down")
        reg = self.reg
        return reg if reg is not None and (namespace, name) == (NS, reg.source_name) else None

    async def active_spec(self, reg: Registration) -> Spec:
        return Spec(reg.active_spec, reg.namespace, reg.source_name, self.ops)


async def _never(*_: Any) -> Any:
    raise AssertionError("the runner is the broker's to call")


class Runs:
    """The broker's `run`: what it was asked, answered by `answer` with the leg it got."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.calls: list[tuple[list[Leg], float, LiveReach]] = []
        self.answer: Any = lambda leg: _ended(leg, "searched", table=_table(), as_of=READ_AT)
        monkeypatch.setattr(broker, "run", self.run)

    async def run(self, legs: Sequence[Leg], deadline: float, reach: LiveReach) -> list[LegResult]:
        self.calls.append((list(legs), deadline, reach))
        return [self.answer(leg) for leg in legs]


@pytest.fixture
def registry(monkeypatch: pytest.MonkeyPatch) -> Registry:
    return Registry(monkeypatch)


@pytest.fixture
def runs(monkeypatch: pytest.MonkeyPatch) -> Runs:
    return Runs(monkeypatch)


async def _fresh(
    served: Served | None = None, reach: LiveReach | None = None
) -> entity_fresh.EntityFresh:
    return await entity_fresh.run_entity_fresh(
        ORG, served or _served(), reach or _reach(), deadline=DEADLINE
    )


async def test_an_answered_call_serves_its_rows(registry: Registry, runs: Runs) -> None:
    got = await _fresh()

    assert got.fresh == Fresh(
        read_at=READ_AT,
        changed=False,
        state="present",
        rows=[{"id": "abc", "status": "running"}, {"id": "abc", "status": "draining"}],
        rows_cut=False,
    )
    assert (got.unavailable, got.outcome) == (None, "ok")
    assert got.leg == LegCoverage(leg=LEG, state="searched", hits=2, ms=40)


async def test_the_call_is_the_binding_read_upstream_for_the_caller_until_the_deadline(
    registry: Registry, runs: Runs
) -> None:
    reach = _reach()

    await _fresh(reach=reach)

    [([leg], deadline, ran_for)] = runs.calls
    assert (leg.registration, leg.operation, leg.kind) == (REG, OP, "op")
    assert dict(leg.params) == {"id": "abc"}
    # The cache never answers it, and its audit row names the entity.
    assert (leg.max_age_s, leg.locator) == (0, ADDRESS)
    assert deadline == DEADLINE and ran_for is reach
    reach.admits.assert_awaited_once_with(NS)  # type: ignore[attr-defined]


@pytest.mark.parametrize(
    ("state", "reason", "table"),
    [
        ("partial", "hits", _table(ROWS[:1])),
        ("cut_off", "bytes", _table(ROWS[:1])),
        ("searched", None, _table(ROWS[:1], total=2)),
    ],
)
async def test_rows_the_operation_or_its_bound_left_out_mark_the_answer_cut(
    registry: Registry, runs: Runs, state: LegState, reason: str | None, table: ResultTable
) -> None:
    runs.answer = lambda leg: _ended(leg, state, reason, table=table, as_of=READ_AT)

    got = await _fresh()

    assert got.fresh is not None and got.fresh.rows_cut is True
    assert got.fresh.rows == [{"id": "abc", "status": "running"}]
    assert got.leg == LegCoverage(leg=LEG, state=state, reason=reason, hits=1, ms=40)


async def test_a_call_that_read_no_row_answers_unknown(registry: Registry, runs: Runs) -> None:
    runs.answer = lambda leg: _ended(leg, "searched", table=_table(()), as_of=READ_AT)

    got = await _fresh()

    assert got.fresh is not None
    assert (got.fresh.state, got.fresh.rows, got.fresh.rows_cut) == ("unknown", [], False)


@pytest.mark.parametrize(
    ("state", "reason", "retry", "outcome", "leg"),
    [
        (
            "rate_limited",
            None,
            3.0,
            "rate_limited",
            LegCoverage(leg=LEG, state="rate_limited", ms=40, retry_after_s=3.0),
        ),
        (
            "cut_off",
            "deadline",
            None,
            "deadline",
            LegCoverage(leg=LEG, state="cut_off", reason="deadline", ms=40),
        ),
        (
            "unavailable",
            "breaker_open",
            9.0,
            "unavailable",
            LegCoverage(
                leg=LEG, state="unavailable", reason="breaker_open", ms=40, retry_after_s=9
            ),
        ),
        (
            "skipped",
            "budget",
            None,
            "unavailable",
            LegCoverage(leg=LEG, state="skipped", reason="budget", ms=40),
        ),
        # A call the engine refuses once started (its estimate over the operation's cost
        # ceiling) is no refusal of the key: the binding reads records of this kind.
        (
            "refused",
            "estimate_over_budget",
            None,
            "unavailable",
            LegCoverage(leg=LEG, state="refused", reason="estimate_over_budget", ms=40),
        ),
        *(
            (
                state,
                reason,
                None,
                "not_permitted",
                LegCoverage(leg=LEG, state="skipped", reason="not_permitted"),
            )
            for state, reason in (
                ("not_found", None),
                ("skipped", "identity"),
                ("skipped", "owner"),
                ("skipped", "audience"),
            )
        ),
    ],
)
async def test_each_way_a_leg_ends_without_rows_maps_onto_the_answer_and_its_leg(
    registry: Registry,
    runs: Runs,
    state: str,
    reason: str | None,
    retry: float | None,
    outcome: str,
    leg: LegCoverage,
) -> None:
    runs.answer = lambda ran: _ended(ran, state, reason, retry_after_s=retry)

    got = await _fresh()

    assert (got.fresh, got.unavailable, got.outcome, got.leg) == (None, outcome, outcome, leg)


async def test_a_kind_with_no_binding_runs_nothing(registry: Registry, runs: Runs) -> None:
    reach = _reach()

    got = await _fresh(_served(live=None), reach)

    assert (got.fresh, got.unavailable) == (None, "no_binding")
    assert got.leg == LegCoverage(leg="live", state="skipped", reason="not_configured")
    assert runs.calls == [] and registry.heads == []
    reach.admits.assert_not_awaited()  # type: ignore[attr-defined]


@pytest.mark.parametrize(
    ("reach", "outcome", "leg"),
    [
        (
            _reach(False),
            "not_permitted",
            LegCoverage(leg=LEG, state="skipped", reason="not_permitted"),
        ),
        (
            _reach(False, org="other"),
            "not_permitted",
            LegCoverage(leg=LEG, state="skipped", reason="not_permitted"),
        ),
        (
            _reach(None),
            "unavailable",
            LegCoverage(leg=LEG, state="unavailable", reason="reach_unverified"),
        ),
    ],
)
async def test_a_reach_that_does_not_admit_the_namespace_reads_no_registry(
    registry: Registry, runs: Runs, reach: LiveReach, outcome: str, leg: LegCoverage
) -> None:
    got = await _fresh(reach=reach)

    assert (got.fresh, got.unavailable, got.leg) == (None, outcome, leg)
    assert runs.calls == [] and registry.heads == []


@pytest.mark.parametrize(("grant", "outcome"), [(None, "not_permitted"), (Role.VIEWER, "ok")])
async def test_a_delegated_reach_reads_as_far_as_the_delegators_grant(
    registry: Registry,
    runs: Runs,
    monkeypatch: pytest.MonkeyPatch,
    grant: Role | None,
    outcome: str,
) -> None:
    """Fails when the reach is the token's own and not the request's effective one
    (`broker.request_reach`): a delegated token whose claim holds the namespace reads it
    only where its delegator's live grant does too, so where the delegator holds none the
    read answers `not_permitted` before the registry is read."""
    asked: list[tuple[str, str]] = []

    async def creator_grant(org: str, namespace: str, creator: str) -> Role | None:
        asked.append((namespace, creator))
        return grant

    monkeypatch.setattr(authz, "creator_grant", creator_grant)
    monkeypatch.setattr(authz, "may_be_restricted", AsyncMock(return_value=False))
    monkeypatch.setattr(authz, "is_org_readable_code_namespace", AsyncMock(return_value=False))
    monkeypatch.setattr(tenancy, "acted_for_and_held", AsyncMock())
    monkeypatch.setattr(delegation, "creator_account_active", AsyncMock(return_value=True))
    auth = principal("viewer", org=ORG, namespaces=(NS,), subject="sa:helper", creator="ana")
    bound = auth_reach.Reach(
        org=ORG,
        mode="delegated",
        bot="sa:helper",
        person="ana",
        audience=auth_reach.Audience("user", "ana", "user:ana"),
        delegation_id="d-1",
    )

    with acting_as(auth), auth_reach.bound(bound):
        reach = broker.request_reach(auth)
        got = await _fresh(reach=reach)

    assert (reach.delegation_id, reach.narrowed) == ("d-1", False)
    assert asked == [(NS, "ana")] and got.outcome == outcome
    if grant is None:
        assert got.leg == LegCoverage(leg=LEG, state="skipped", reason="not_permitted")
        assert runs.calls == [] and registry.heads == []
    else:
        [(_, _, ran_for)] = runs.calls
        assert ran_for is reach


async def test_a_long_namespace_is_cut_from_the_left_in_the_leg_name(runs: Runs) -> None:
    namespace = "team-" + "x" * 120
    served = Served(_stored(namespace, "abc", kind="instance"), CALL)

    name = (await _fresh(served, _reach(False))).leg.leg

    assert len(name) == LEG_CHARS and name.startswith("live:x") and name.endswith("x/inventory")


@pytest.mark.parametrize("gone", ["registration", "operation"])
async def test_a_binding_whose_source_or_operation_is_gone_answers_no_binding(
    registry: Registry, runs: Runs, gone: str
) -> None:
    if gone == "registration":
        registry.reg = None
    else:
        registry.ops = {}

    got = await _fresh()

    assert (got.fresh, got.unavailable) == (None, "no_binding")
    assert got.leg == LegCoverage(leg=LEG, state="skipped", reason="not_configured")
    assert runs.calls == []


async def test_an_operation_that_refuses_the_key_answers_no_binding_and_sends_nothing(
    registry: Registry, runs: Runs
) -> None:
    numeric = Param("id", "string", required=True, pattern="^[0-9]+$")
    registry.ops = {OP.id: dataclasses.replace(OP, params=(numeric,))}

    got = await _fresh()

    assert (got.fresh, got.unavailable) == (None, "no_binding")
    assert (got.leg.state, got.leg.reason) == ("refused", "param_invalid")
    assert runs.calls == []


async def test_an_engine_this_build_lacks_answers_unavailable(
    registry: Registry, runs: Runs, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(engines, "adapter", lambda engine: None)

    got = await _fresh()

    assert (got.fresh, got.unavailable) == (None, "unavailable")
    assert (got.leg.state, got.leg.reason) == ("unavailable", "registration_refused")
    assert runs.calls == []


async def test_a_registry_that_cannot_be_read_answers_unavailable(
    registry: Registry, runs: Runs
) -> None:
    registry.fails = True

    got = await _fresh()

    assert (got.fresh, got.unavailable) == (None, "unavailable")
    assert got.leg == LegCoverage(leg=LEG, state="unavailable")
    assert runs.calls == []

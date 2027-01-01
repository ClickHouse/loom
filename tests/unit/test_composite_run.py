"""A composite read's call (`server.knowledge.app.composite_run`) over fake ops: the
parts run in their waves, each through its op's input model and handler, bound to the
parameters and to what earlier parts answered, every step of it under the call's deadline
and at most `PARTS_AT_ONCE` parts of a request at a time; each part answers its own status
and reason while the others return; a part out of the caller's reach equals a part in a
namespace that does not exist, and a part in a restricted one leaves the audit row a
direct call leaves; a live part the request's audience alone cut is skipped for it; the
entry fits the call's share of the reply budget, or is refused when it cannot; only a
part whose result the entry keeps records its read receipts; live parts run through
`live.query`'s own handler, storing no handle; and through `live.query` a composite the
caller cannot run answers as a missing operation, and the reply's leg of a composite call
reads `audience` only when the audience's cut alone kept it from `ok`."""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import pytest
from loom import WITHHELD_FOR_AUDIENCE
from loom.audience import asker_note
from pydantic import BaseModel, ConfigDict

from server.auth import authz
from server.auth import reach as auth_reach
from server.clients import upstream_draw
from server.code.domain import units
from server.core import ch, read_envelope, request_work
from server.core.datetimes import naive_utc_now_ms
from server.core.errors import LimitExceededError, NotFoundError, ValidationError
from server.core.logging_config import request_id_var
from server.core.read_envelope import ABSENCE_SENTENCE, LegCoverage, ReplyBudget, SourceCoverage
from server.identity.app import namespace_classification, policy_gate
from server.identity.app.policy_gate import PolicyForbiddenError
from server.identity.domain import read_scope
from server.identity.domain.policy_rules import PolicyDecision
from server.knowledge.app import composite_run
from server.knowledge.domain import composites as dom
from server.knowledge.store import composites as store
from server.live.api.models import (
    CompositePart,
    LiveCallIn,
    LiveCallResult,
    LiveCallStats,
    LiveQueryInput,
    LiveQueryOutput,
)
from server.live.app import broker, handles, query, registrations
from server.live.app.engines.clickhouse import statement_id
from server.live.domain import jsonrows
from server.live.domain.model import EngineAnswer, Leg, LegContext, LegStats, Spec
from server.live.store import sources
from server.memory.app import read_receipts, receipt_commit
from server.operations import registry
from server.settings import settings
from tests.fixtures.composite_decl import LIVE_OP, WAVES, composite_decl
from tests.fixtures.live.audience import GROUP
from tests.fixtures.live.audit import audit_rows, drained
from tests.fixtures.live.clickhouse import ch_operation, clickhouse_registration
from tests.fixtures.live.registrations import ScriptedReach, reach
from tests.unit.principals import principal

ORG, NS, NAME = "acme", "eng", "blocker_fixes"
BLOCKERS = ["doc://acme/issues/1", "doc://acme/issues/2"]
FIXES = ["doc://acme/changes/10", "doc://acme/changes/11"]
BACKPORTS = ["doc://acme/changes/20"]


class Out(BaseModel):
    """An op's answer as a fake handler gives it: any fields."""

    model_config = ConfigDict(extra="allow")


def _row(
    raw: dict[str, Any] | None = None, *, state: store.State = "approved"
) -> store.CompositeRow:
    decl = dom.parse(raw or composite_decl(), max_parts=16)
    return store.CompositeRow(
        org=ORG,
        namespace=NS,
        name=decl.name,
        digest=dom.digest(decl),
        description=decl.description,
        declaration=dom.declaration_json(decl),
        state=state,
        set_at=naive_utc_now_ms(),
        approved_at=naive_utc_now_ms() if state == "approved" else None,
        version=1,
    )


def _search(model: Any) -> Out:
    return Out(knowledge={"results": [{"source_uri": u, "namespace": NS} for u in BLOCKERS]})


def _fetch(model: Any) -> Out:
    """The items asked for, each found, and the items linked to them: the fixes of
    blockers, the backports of fixes."""
    asked = [i.source_uri for i in model.items or ()]
    linked = FIXES if "fixed_by" in model.links.relations else BACKPORTS
    nodes = [{"address": u, "hop": 0, "state": "live", "kind": "document"} for u in asked]
    nodes += [{"address": u, "hop": 1, "state": "live", "kind": "document"} for u in linked]
    items = [{"source_uri": u, "namespace": NS, "found": True} for u in asked]
    return Out(found=True, source_uri="", items=items, graph={"nodes": nodes, "edges": []})


def _query(model: Any) -> Out:
    columns = [{"name": "target_branch", "type": "String"}, {"name": "changes", "type": "UInt64"}]
    return Out(columns=columns, rows=[["main", 3], ["release-1", 1]], truncated=False)


def _live(model: Any) -> LiveQueryOutput:
    call = LiveCallResult(
        id=model.calls[0].id or "",
        op=model.calls[0].op or "",
        status="ok",
        columns=[["title", "String"]],
        rows=[{"title": "Release notes"}],
        row_count=1,
    )
    return LiveQueryOutput(request_id="r", calls=[call])


@dataclass
class World:
    rows: list[store.CompositeRow] = field(default_factory=lambda: [_row()])
    answers: dict[str, Callable[[Any], Any]] = field(
        default_factory=lambda: {
            "search.query": _search,
            "knowledge.get": _fetch,
            "knowledge.query": _query,
            "live.query": _live,
        }
    )
    # The input each op's handler received, in call order.
    seen: dict[str, list[Any]] = field(default_factory=dict)
    # The reply budget each handler ran under.
    budgets: list[int | None] = field(default_factory=list)
    gated: list[tuple[str, dict[str, Any]]] = field(default_factory=list)
    deny: set[str] = field(default_factory=set)
    # The answers whose receipts were recorded or committed, by handler name.
    recorded: list[tuple[str, Any]] = field(default_factory=list)

    def inputs(self, op: str) -> list[Any]:
        return self.seen.get(op, [])


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> World:
    w = World()

    async def serving(
        org: str, namespaces: Any, *, names: Any = (), cap: int
    ) -> list[store.CompositeRow]:
        return [
            r
            for r in w.rows
            if (r.org, r.state) == (org, "approved")
            and r.namespace in namespaces
            and r.name in names
        ][:cap]

    def fake(op: str) -> Callable[[Any], Awaitable[Any]]:
        async def handler(model: Any) -> Any:
            w.seen.setdefault(op, []).append(model)
            w.budgets.append(read_envelope.current_budget().chars)
            out = w.answers[op](model)
            return await out if asyncio.iscoroutine(out) else out

        handler.__name__ = op
        return read_receipts.records_receipts(lambda _i, _o: [])(handler)

    async def gate(op: Any, identity: dict[str, Any], raw: Any, *, request_id: str = "") -> None:
        w.gated.append((op.name, identity))
        if op.name in w.deny:
            denied = PolicyDecision("deny", ["r"], [], [], enforcing_rules=["r"])
            raise PolicyForbiddenError("denied", denied)

    async def commit(name: str, input: Any, out: Any, *_: Any, **__: Any) -> None:
        w.recorded.append((name, out))

    ops = dict(registry.OPERATIONS_BY_NAME)
    for op in dom.PART_OPS.values():
        ops[op] = replace(ops[op], handler=fake(op))
    monkeypatch.setattr(registry, "OPERATIONS_BY_NAME", ops)
    monkeypatch.setattr(store, "serving", serving)
    monkeypatch.setattr(policy_gate, "gate", gate)
    monkeypatch.setattr(read_receipts, "_commit_answer", commit)
    return w


def _call(**params: Any) -> LiveCallIn:
    return LiveCallIn(op=f"{NS}/composite/{NAME}", params=params or {"topic": "crash"})


async def _run(
    who: ScriptedReach | None = None, call: LiveCallIn | None = None, *, seconds: float = 5.0
) -> composite_run.CompositeCall:
    deadline = time.monotonic() + seconds
    run = await composite_run.run_call(
        ORG, NS, NAME, call or _call(), reach=who or reach(), deadline=deadline
    )
    assert run is not None
    return run


def _parts(run: composite_run.CompositeCall) -> dict[str, Any]:
    return {p.wire.id: p.wire for p in run.parts or ()}


# ---- the waves and the bindings


async def test_the_parts_run_in_waves_each_bound_to_what_earlier_parts_answered(
    world: World,
) -> None:
    run = await _run()
    assert run.status == "ok" and run.digest == world.rows[0].digest
    assert dom.waves(dom.parse(composite_decl(), max_parts=16)) == WAVES
    assert {k: p.status for k, p in _parts(run).items()} == dict.fromkeys(
        ("blockers", "branches", "fixes", "lines"), "ok"
    )
    (search,) = world.inputs("search.query")
    assert (search.query, search.namespace, search.namespace_scope) == ("crash", NS, "this")
    fixes, lines = world.inputs("knowledge.get")
    assert [i.source_uri for i in fixes.items] == BLOCKERS
    assert [i.source_uri for i in lines.items] == FIXES
    assert run.params == {"topic": "crash"}
    assert [leg.leg for leg in run.coverage.legs] == [
        "part:blockers",
        "part:branches",
        "part:fixes",
        "part:lines",
    ]
    assert run.coverage.complete is True
    # The history policy gate judged each part as a direct call of its op.
    assert sorted(op for op, _ in world.gated) == [
        "knowledge.get",
        "knowledge.get",
        "knowledge.query",
        "search.query",
    ]


async def test_the_parts_of_a_wave_run_at_once(world: World) -> None:
    barrier = asyncio.Barrier(2)

    async def meet(answer: Callable[[Any], Any], model: Any) -> Any:
        await asyncio.wait_for(barrier.wait(), timeout=1)
        return answer(model)

    world.answers["search.query"] = lambda m: meet(_search, m)
    world.answers["knowledge.query"] = lambda m: meet(_query, m)
    run = await _run()
    assert _parts(run)["blockers"].status == _parts(run)["branches"].status == "ok"


async def test_a_list_past_its_fields_most_is_cut_and_named(world: World) -> None:
    many = [f"doc://acme/issues/{i}" for i in range(250)]
    world.answers["search.query"] = lambda m: Out(
        knowledge={"results": [{"source_uri": u} for u in many]}
    )
    run = await _run()
    fixes = world.inputs("knowledge.get")[0]
    assert len(fixes.items) == 200
    assert [a.model_dump(exclude_none=True) for a in _parts(run)["fixes"].applied] == [
        {"field": "fixes.items[].source_uri", "requested": 250, "served": 200}
    ]


async def test_the_parts_of_a_request_run_at_most_parts_at_once_across_its_calls(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(composite_run, "PARTS_AT_ONCE", 2)
    running, most = 0, 0

    async def counted(answer: Callable[[Any], Any], model: Any) -> Any:
        nonlocal running, most
        running += 1
        most = max(most, running)
        await asyncio.sleep(0.02)
        running -= 1
        return answer(model)

    for op, answer in list(world.answers.items()):
        world.answers[op] = lambda m, a=answer: counted(a, m)
    who, deadline = reach(), time.monotonic() + 5
    calls = [composite_run.route(ORG, NS, NAME, _call(), who, deadline) for _ in range(2)]
    entries = await asyncio.gather(*calls)
    assert [e.status for e in entries] == ["ok", "ok"]
    assert most == 2
    # Another request has slots of its own.
    running, most = 0, 0
    calls = [composite_run.route(ORG, NS, NAME, _call(), reach(), deadline) for _ in range(2)]
    await asyncio.gather(*calls)
    assert most == 4


# ---- the deadline


async def test_a_part_past_the_deadline_is_cut_off_while_the_others_return(world: World) -> None:
    async def slow(model: Any) -> Any:
        await asyncio.sleep(5)
        return _query(model)

    world.answers["knowledge.query"] = slow
    began = time.monotonic()
    run = await _run(seconds=0.3)
    assert time.monotonic() - began < 0.3 + 0.2
    parts = _parts(run)
    assert (parts["branches"].status, parts["branches"].reason) == ("cut_off", "deadline")
    assert parts["branches"].result is None and parts["branches"].receipt is None
    assert {k: p.status for k, p in parts.items() if k != "branches"} == dict.fromkeys(
        ("blockers", "fixes", "lines"), "ok"
    )
    assert run.status == "partial" and run.coverage.complete is False


async def test_every_step_of_a_part_runs_under_the_deadline(world: World) -> None:
    """A reach check that outlives the deadline cuts its part off, as a handler that does;
    the call still ends within the deadline."""
    world.rows = [_row(composite_decl(cross_namespace=True))]
    who = reach()
    checked = who.admits

    async def slow_on_ops(namespace: str, role: Any = None) -> bool | None:
        if namespace == "ops":
            await asyncio.sleep(5)
        return await checked(namespace, role)

    who.admits = slow_on_ops  # type: ignore[method-assign]
    began = time.monotonic()
    parts = _parts(await _run(who, seconds=0.3))
    assert time.monotonic() - began < 0.3 + 0.2
    assert (parts["ops_target"].status, parts["ops_target"].reason) == ("cut_off", "deadline")
    assert world.inputs("knowledge.get") and all(
        m.namespace != "ops" for m in world.inputs("knowledge.get")
    )
    assert parts["blockers"].status == "ok"


async def test_a_serving_read_past_the_deadline_answers_cut_off_naming_nothing(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def slow(*_: Any, **__: Any) -> list[store.CompositeRow]:
        await asyncio.sleep(5)
        return []

    monkeypatch.setattr(store, "serving", slow)
    began = time.monotonic()
    entry = await composite_run.route(ORG, NS, NAME, _call(), reach(), time.monotonic() + 0.2)
    assert time.monotonic() - began < 0.2 + 0.2
    assert entry.model_dump(exclude_none=True, exclude_defaults=True) == {
        "id": "",
        "op": f"{NS}/composite/{NAME}",
        "status": "cut_off",
        "reason": "deadline",
    }
    assert world.seen == {}


async def test_a_live_part_is_sent_what_is_left_of_the_deadline(world: World) -> None:
    world.rows = [_row(composite_decl(live=True))]
    run = await _run(seconds=2.0)
    (live,) = world.inputs("live.query")
    assert 1_500 < live.deadline_ms <= 2_000 - composite_run.LIVE_RESERVE_MS
    assert [c.model_dump(exclude_none=True) for c in live.calls] == [
        {"id": "status", "op": LIVE_OP, "params": {}, "estimate_only": False, "format": "objects"}
    ]
    status = _parts(run)["status"]
    assert status.status == "ok" and status.result is not None
    assert status.result["rows"] == [{"title": "Release notes"}]
    assert not {"id", "status", "reason", "receipt"} & set(status.result)


async def test_a_live_part_with_no_time_left_is_cut_off_unsent(world: World) -> None:
    world.rows = [_row(composite_decl(live=True))]
    run = await _run(seconds=0.05)
    assert world.inputs("live.query") == []
    assert (_parts(run)["status"].status, _parts(run)["status"].reason) == ("cut_off", "deadline")


async def test_a_live_parts_own_status_is_the_parts(world: World) -> None:
    world.rows = [_row(composite_decl(live=True))]

    def limited(model: Any) -> LiveQueryOutput:
        call = LiveCallResult(id="status", op=LIVE_OP, status="rate_limited", retry_after_s=2.0)
        return LiveQueryOutput(request_id="r", calls=[call])

    world.answers["live.query"] = limited
    status = _parts(await _run())["status"]
    assert status.status == "rate_limited" and status.result is not None
    assert status.result["retry_after_s"] == 2.0
    assert not {"id", "status", "reason", "receipt"} & set(status.result)


# ---- reach, scope and policy


async def test_a_part_out_of_reach_equals_one_in_a_namespace_that_does_not_exist(
    world: World,
) -> None:
    world.rows = [_row(composite_decl(cross_namespace=True))]
    hidden = _parts(await _run(reach(ops=False)))["ops_target"]
    unverified = _parts(await _run(reach(ops=None)))["ops_target"]

    async def missing(model: Any) -> Any:
        raise NotFoundError("Document not found: doc://acme/ops/target")

    world.answers["knowledge.get"] = missing
    gone = _parts(await _run())["ops_target"]
    assert hidden == unverified == gone
    assert hidden.model_dump(exclude_none=True) == {
        "id": "ops_target",
        "kind": "fetch",
        "status": "not_found",
        "coverage": hidden.coverage.model_dump(exclude_none=True),
        "elapsed_ms": 0,
        "applied": [],
    }
    # The handler ran for the namespace that exists, and found nothing there.
    assert "ops" in {m.namespace for m in world.inputs("knowledge.get")}


async def test_a_namespace_out_of_reach_runs_no_handler(world: World) -> None:
    world.rows = [_row(composite_decl(cross_namespace=True))]
    who = reach(ops=False)
    await _run(who)
    assert ("ops", registry.OPERATIONS_BY_NAME["knowledge.get"].required_role) in who.reads
    assert all(m.namespace != "ops" for m in world.inputs("knowledge.get"))


@pytest.mark.parametrize(
    ("caller_reads", "answer"), [(True, ("skipped", "audience")), (False, ("not_found", None))]
)
async def test_a_live_part_the_audience_alone_cut_is_skipped_for_it(
    world: World, monkeypatch: pytest.MonkeyPatch, caller_reads: bool, answer: tuple[str, Any]
) -> None:
    """Under an audience that narrows the read, a live part in a namespace the caller reads
    and the audience does not answers `skipped: audience`, as its call sent alone does, so
    the call's coverage tells the asker; one the caller cannot read answers `not_found`.
    Neither runs."""
    decl = composite_decl(live=True)
    decl["parts"][-1]["request"]["op"] = "ops/docs/recent"
    world.rows = [_row(decl)]

    async def row_reach(org: str, namespace: str, role: Any = None) -> bool:
        return caller_reads

    monkeypatch.setattr(authz, "row_reach", row_reach)
    # The caller's reach under an audience that does not read `ops`.
    who = reach(ops=False)
    who.narrowed = True
    entry = await composite_run.route(ORG, NS, NAME, _call(), who, time.monotonic() + 5)
    assert entry.parts is not None
    status = {p.id: p for p in entry.parts}["status"]
    assert (status.status, status.reason) == answer
    assert world.inputs("live.query") == []
    note = asker_note(entry.model_dump(mode="json"))
    assert note == (WITHHELD_FOR_AUDIENCE if caller_reads else None)


async def test_a_policy_deny_refuses_the_part(world: World) -> None:
    world.deny = {"knowledge.query"}
    run = await _run()
    branches = _parts(run)["branches"]
    assert (branches.status, branches.reason) == ("refused", "policy")
    assert world.inputs("knowledge.query") == []
    assert run.status == "partial"
    _, identity = next(g for g in world.gated if g[0] == "knowledge.query")
    assert (identity["org"], identity["namespace"]) == (ORG, NS)


async def test_a_read_scope_the_op_does_not_keep_refuses_the_part(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(read_scope, "request_read_narrowed", lambda auth: True)
    monkeypatch.setattr(read_scope, "honours_read_scope", lambda op: op != "knowledge.query")
    branches = _parts(await _run())["branches"]
    assert (branches.status, branches.reason) == ("refused", "not_permitted")
    assert world.inputs("knowledge.query") == []


async def test_a_part_in_a_restricted_namespace_leaves_the_audit_row_a_direct_call_leaves(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    noted: list[tuple[str, str, str]] = []

    async def emit(event_type: str, **kw: Any) -> str:
        assert event_type == "namespace.restricted_access"
        noted.append((kw["namespace"], kw["subject"]["op"], kw["subject"]["transport"]))
        return "hash"

    monkeypatch.setattr("server.observability.audit.emit", emit)
    monkeypatch.setattr(settings, "restricted_audit_inline", True)
    monkeypatch.setattr(namespace_classification, "is_restricted_cached", lambda o, n: n == "ops")
    monkeypatch.setattr(composite_run, "current_auth", lambda: principal("viewer", org=ORG))
    world.rows = [_row(composite_decl(cross_namespace=True))]
    await _run()
    assert noted == [("ops", "knowledge.get", composite_run.PART_TRANSPORT)]
    # A part out of reach reads nothing and leaves none.
    noted.clear()
    await _run(reach(ops=False))
    assert noted == []


async def test_each_part_runs_as_a_step_of_the_request_in_the_query_log(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    tags: dict[str, str] = {}
    serving = store.serving

    async def tagged(*a: Any, **kw: Any) -> list[store.CompositeRow]:
        tags["serving"] = ch.current_query_tag()
        return await serving(*a, **kw)

    def noting(op: str) -> Callable[[Any], Any]:
        answer = world.answers[op]

        def note(model: Any) -> Any:
            tags[op] = ch.current_query_tag()
            return answer(model)

        return note

    monkeypatch.setattr(store, "serving", tagged)
    for op in list(world.answers):
        world.answers[op] = noting(op)
    with ch.query_tag("live.query r1"):
        await _run()
        assert ch.current_query_tag() == "live.query r1"
    assert tags == {
        "serving": f"live.query r1 {composite_run.SERVING_TAG}",
        "search.query": "live.query r1 search.query",
        "knowledge.get": "live.query r1 knowledge.get",
        "knowledge.query": "live.query r1 knowledge.query",
    }


# ---- a part that fails


async def test_a_dependent_of_a_part_that_did_not_answer_is_skipped(world: World) -> None:
    async def slow(model: Any) -> Any:
        await asyncio.sleep(5)
        return _search(model)

    world.answers["search.query"] = slow
    run = await _run(seconds=0.2)
    parts = _parts(run)
    assert parts["blockers"].status == "cut_off"
    assert [(parts[p].status, parts[p].reason) for p in ("fixes", "lines")] == [
        ("skipped", "input_unavailable"),
        ("skipped", "input_unavailable"),
    ]
    assert run.coverage.complete is False


async def test_a_dependent_of_a_part_that_found_nothing_narrows_the_call(world: World) -> None:
    world.answers["search.query"] = lambda m: Out(knowledge={"results": []})
    run = await _run()
    parts = _parts(run)
    assert [(parts[p].status, parts[p].reason) for p in ("fixes", "lines")] == [
        ("skipped", "input_empty"),
        ("skipped", "input_empty"),
    ]
    assert world.inputs("knowledge.get") == []
    assert run.status == "ok" and run.coverage.complete is True


def test_a_part_reads_its_inputs_state() -> None:
    assert dom.unrun_reason([("ok", None), ("partial", "hits")]) is None
    assert dom.unrun_reason([("ok", None), ("skipped", "input_empty")]) == "input_empty"
    assert dom.unrun_reason([("cut_off", "deadline"), ("skipped", "input_empty")]) == (
        "input_unavailable"
    )
    assert dom.unrun_reason([("skipped", "input_unavailable")]) == "input_unavailable"


async def test_a_dependent_of_nothing_found_is_ok_and_complete(world: World) -> None:
    def no_links(model: Any) -> Out:
        out = _fetch(model)
        out.graph = {"nodes": [n for n in out.graph["nodes"] if n["hop"] == 0], "edges": []}
        return out

    world.answers["knowledge.get"] = no_links
    run = await _run()
    lines = _parts(run)["lines"]
    assert (lines.status, lines.reason) == ("skipped", "input_empty")
    assert run.status == "ok" and run.coverage.complete is True


async def test_an_op_limit_below_the_bound_list_refuses_the_part(world: World) -> None:
    calls: list[Any] = []

    async def limited(model: Any) -> Any:
        calls.append(model)
        raise LimitExceededError(
            field="items", setting="knowledge_fetch_max_items", limit=1, sent=2
        )

    world.answers["knowledge.get"] = limited
    run = await _run()
    fixes = _parts(run)["fixes"]
    assert (fixes.status, fixes.reason) == ("refused", "limit_exceeded")
    assert fixes.rewrite == {"setting": "knowledge_fetch_max_items", "limit": 1, "sent": 2}
    assert len(calls) == 1
    assert _parts(run)["branches"].status == "ok"


async def test_a_bound_value_of_the_wrong_type_refuses_the_part(world: World) -> None:
    world.answers["search.query"] = lambda m: Out(
        knowledge={"results": [{"source_uri": {"not": "an address"}}]}
    )
    fixes = _parts(await _run())["fixes"]
    assert (fixes.status, fixes.reason) == ("refused", "invalid_request")
    assert world.inputs("knowledge.get") == []


async def test_an_unexpected_error_fails_its_part_alone_and_logs_no_value(
    world: World, caplog: pytest.LogCaptureFixture
) -> None:
    async def broken(model: Any) -> Any:
        raise RuntimeError("secret-value-in-the-message")

    world.answers["knowledge.query"] = broken
    with caplog.at_level(logging.WARNING, logger=composite_run.__name__):
        run = await _run()
    parts = _parts(run)
    assert (parts["branches"].status, parts["branches"].reason) == ("unavailable", "internal_error")
    assert parts["lines"].status == "ok"
    assert "secret-value" not in caplog.text and "RuntimeError" in caplog.text
    reasons = [p.reason for p in parts.values() if p.reason]
    assert all(r == r.lower() for r in reasons)


async def test_a_handler_validation_error_is_an_invalid_request(world: World) -> None:
    async def refused(model: Any) -> Any:
        raise ValidationError("bad group column", field="group_by")

    world.answers["knowledge.query"] = refused
    branches = _parts(await _run())["branches"]
    assert (branches.status, branches.reason) == ("refused", "invalid_request")


# ---- what runs


async def test_only_an_approved_digest_runs(world: World) -> None:
    newer = _row(
        {**composite_decl(), "description": "A newer version of the read."}, state="pending"
    )
    world.rows.append(newer)
    run = await _run()
    assert run.digest == world.rows[0].digest != newer.digest
    for rows in (
        [],
        [replace(world.rows[0], state="removed")],
        [replace(world.rows[0], state="pending")],
        [replace(world.rows[0], declaration="{not json")],
    ):
        world.rows = rows
        assert (
            await composite_run.run_call(
                ORG, NS, NAME, _call(), reach=reach(), deadline=time.monotonic() + 5
            )
            is None
        )


async def test_a_refused_call_runs_no_part(world: World) -> None:
    for call, reason in (
        (LiveCallIn(op=f"{NS}/composite/{NAME}", estimate_only=True), "estimate_unsupported"),
        (LiveCallIn(op=f"{NS}/composite/{NAME}", max_rows=5), "param_invalid"),
        (_call(topic=5), "param_invalid"),
        (_call(n="5"), "param_invalid"),
    ):
        run = await _run(call=call)
        assert (run.status, run.reason, run.parts) == ("refused", reason, None)
        assert run.rewrite is not None and run.rewrite["text"]
    assert world.seen == {}


async def test_a_default_the_card_leaves_out_binds_nothing(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A default a refusing finding holds now is left off the card, so the call neither
    sends it to a part, answers it in `params` nor shows it in the schema of a refused
    parameter; one sent in the call still binds."""
    raw = composite_decl()
    raw["params"].append({"name": "board", "type": "string", "default": "triage"})
    raw["parts"][0]["bindings"].append({"path": "facets.board", "param": "board"})
    world.rows = [_row(raw)]
    monkeypatch.setattr(settings, "catalog_lint_agent_phrases", "triage")
    run = await _run()
    assert run.status == "ok" and run.params == {"topic": "crash"}
    assert world.inputs("search.query")[0].facets == {"status": "blocker"}
    run = await _run(call=_call(topic="crash", board="intake"))
    assert run.params == {"topic": "crash", "board": "intake"}
    assert world.inputs("search.query")[1].facets == {"status": "blocker", "board": "intake"}
    run = await _run(call=_call(topic="crash", board=5))
    assert (run.status, run.reason) == ("refused", "param_invalid")
    assert run.rewrite is not None and run.rewrite["param"] == "board"
    assert run.rewrite["schema"]["type"] == "string" and "default" not in run.rewrite["schema"]


def test_parameters_bind_as_a_live_operations_do() -> None:
    raw = composite_decl()
    raw["params"] += [
        {"name": "n", "type": "integer", "default": 5},
        {"name": "tags", "type": "strings"},
    ]
    decl = dom.parse(raw, max_parts=16)
    assert dom.bind_params(decl, {"topic": "crash"}) == {"topic": "crash", "n": 5}
    cases = [
        ({"topic": "a", "x": 1}, "x", None, 1),
        ({}, "topic", {"type": "string", "maxLength": 1000}, None),
        ({"topic": "a", "n": True}, "n", {"type": "integer", "default": 5}, True),
        ({"topic": "a", "n": "5"}, "n", {"type": "integer", "default": 5}, "5"),
        ({"topic": "a", "tags": ["t"] * 101}, "tags", None, ["t"] * 101),
    ]
    for given, param, schema, value in cases:
        with pytest.raises(ValidationError) as e:
            dom.bind_params(decl, given)
        extra = e.value.extra
        assert (extra["reason"], extra["param"], extra["value"]) == ("param_invalid", param, value)
        if schema is not None:
            assert {k: extra["schema"][k] for k in schema} == schema
        elif param == "x":
            assert extra["schema"] is None
    with pytest.raises(ValidationError) as e:
        dom.bind_params(decl, {"topic": "a", "n": "5"})
    assert e.value.message.endswith(" Send it as a JSON number or boolean, not as a string.")


def test_receipts_name_the_answer_that_ran() -> None:
    receipt = dom.part_receipt("knowledge.query", "branches", {"a": 1}, {"rows": [[1]]})
    assert receipt == dom.part_receipt("knowledge.query", "branches", {"a": 1}, {"rows": [[1]]})
    assert len(receipt) == 64
    whole = dom.call_receipt(NS, NAME, "d" * 64, {"topic": "x"}, [receipt, None])
    other = dom.part_receipt("knowledge.query", "branches", {"a": 1}, {"rows": [[2]]})
    assert whole != dom.call_receipt(NS, NAME, "d" * 64, {"topic": "x"}, [other, None])


# ---- the reply budget and the receipts


async def test_each_part_runs_under_its_share_of_the_calls_budget(world: World) -> None:
    with read_envelope.bind_budget(ReplyBudget(chars=30_000)):
        await _run()
        assert read_envelope.current_budget().chars == 30_000
    assert world.budgets == [30_000 // 4] * 4
    world.budgets.clear()
    with read_envelope.bind_budget(ReplyBudget(chars=4_000)):
        await _run()
    assert world.budgets == [composite_run.REPLY_FLOOR_CHARS] * 4


async def test_the_entry_fits_its_share_the_last_result_left_out_first(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    def long_backports(model: Any) -> Out:
        out = _fetch(model)
        if "backport" in model.links.relations:
            out.items = [{**i, "title": "x" * 3_000} for i in out.items]
        return out

    measured: list[LiveCallResult] = []
    measure = composite_run._measure

    def counted(entry: LiveCallResult, budget: ReplyBudget) -> int:
        measured.append(entry)
        return measure(entry, budget)

    world.answers["knowledge.get"] = long_backports
    monkeypatch.setattr(composite_run, "_measure", counted)
    budget = ReplyBudget(chars=8_000)
    with read_envelope.bind_budget(budget):
        entry = await composite_run.route(ORG, NS, NAME, _call(), reach(), time.monotonic() + 5)
    assert units.text_block_chars(entry.model_dump(mode="json"), budget) <= 8_000
    # The whole entry, then the entry with the one result its measure says to leave out.
    assert len(measured) == 2 and measured[-1] == entry
    parts = {p.id: p for p in entry.parts or ()}
    assert parts["lines"].result is None and parts["lines"].truncated is True
    assert parts["lines"].status == "ok" and parts["lines"].receipt is not None
    assert entry.truncated is True and entry.cut is not None
    assert (entry.cut.reason, entry.cut.dropped, entry.cut.next) == ("reply_budget", 1, None)
    assert all(parts[p].result is not None for p in ("blockers", "branches", "fixes"))
    # A part the entry left out records no receipt; the ones it keeps record theirs.
    assert sorted(name for name, _ in world.recorded) == [
        "knowledge.get",
        "knowledge.query",
        "search.query",
    ]


def _timed_entry(ms: int, times: dict[str, Any]) -> LiveCallResult:
    """A composite entry of two search parts that ran `ms` milliseconds, each with one hit
    and `times` beside it in its result."""

    def legs(name: str) -> read_envelope.Coverage:
        leg = LegCoverage(leg=f"part:{name}", state="searched", hits=1, ms=ms)
        return read_envelope.present_coverage([leg], empty=False, view="summary")

    parts = [
        CompositePart(
            id=name,
            kind="search",
            status="ok",
            coverage=legs(name),
            elapsed_ms=ms,
            result={"memory": {"results": [{"id": name, "text": "x" * 300}], **times}},
        )
        for name in ("lines", "fixes")
    ]
    return LiveCallResult(
        id="weekly",
        op="team/composite/weekly",
        status="ok",
        parts=parts,
        coverage=legs("weekly"),
        stats=LiveCallStats(elapsed_ms=ms, upstream_calls=2),
    )


def test_an_entry_takes_the_same_cuts_whatever_time_its_parts_took() -> None:
    """An entry two characters under its share in a run of 7 ms is over it in a run of
    70,000 ms, by the digits its times grew. `fit_entry` measures the entry with every
    time at its widest, so both runs leave out the same result. Fails when the fit reads
    the times as the run reports them: the short run then keeps the result the long run
    leaves out, and a call refused beside the entry names a least that turns on the run."""

    def entry(ms: int) -> LiveCallResult:
        return _timed_entry(ms, {"fallback_elapsed_ms": ms})

    as_run = units.text_block_chars(entry(7).model_dump(mode="json"), ReplyBudget())
    budget = ReplyBudget(chars=as_run + 2)
    short, long = (composite_run.fit_entry(entry(ms), budget) for ms in (7, 70_000))
    assert long.cut is not None and (long.cut.reason, long.cut.dropped) == ("reply_budget", 1)
    assert short.cut == long.cut
    left_out = [[p.result is None for p in e.parts or ()] for e in (short, long)]
    assert left_out == [[False, True]] * 2


def test_an_entry_weighs_each_result_with_its_times_at_their_widest() -> None:
    """Before it measures the entry again, `fit_entry` takes off what each result it
    leaves out should save, and a search's result names many times (`stage_ms`). Were
    the last result weighed as the run wrote it, a short run would count less than the
    entry is over and leave out the next result too, where a long run would not. Both
    runs leave out the last result alone. Fails when a result is weighed as written."""

    def entry(ms: float) -> LiveCallResult:
        stages = {f"stage_{i:02d}": ms for i in range(40)}
        return _timed_entry(int(ms), {"retrieval_work": {"stage_ms": stages}})

    fast = entry(0.3)
    assert fast.parts is not None
    last = units.text_block_chars(query.widest_times(fast.parts[-1].result), ReplyBudget())
    # Over by the last result less 200 characters: leaving that result out is enough.
    budget = ReplyBudget(chars=composite_run._measure(fast, ReplyBudget()) - last + 200)
    short, long = (composite_run.fit_entry(entry(ms), budget) for ms in (0.3, 70_000.5))
    left_out = [[p.result is None for p in e.parts or ()] for e in (short, long)]
    assert left_out == [[False, True]] * 2


def test_an_entry_weighs_a_query_part_s_result_with_its_cells_fenced() -> None:
    """A `query` part's result is a query result, whose every string cell the MCP text
    block fences. `fit_entry` measures the entry as that block writes it: under the
    budget of a transport that fences copied text, an entry 200 characters under its
    share as its parts answered it is over it by its markers, leaves the query result
    out and then fits as it is sent. The same share of a transport that fences nothing
    keeps the result. Fails when the entry is measured with its cells as written: the
    reply then keeps the result and is sent over its budget."""
    searched, queried = _timed_entry(7, {}).parts or ()
    columns = [{"name": name, "type": "string"} for name in ("team", "note")]
    rows = [[f"team {at}", f"note {at}"] for at in range(10)]
    result = {"columns": columns, "rows": rows, "complete": True}
    queried = queried.model_copy(update={"kind": "query", "result": result})
    entry = _timed_entry(7, {}).model_copy(update={"parts": [searched, queried]})
    chars = composite_run._measure(entry, ReplyBudget()) + 200
    fencing = ReplyBudget(chars=chars, fences_copied_text=True)
    assert composite_run._measure(entry, fencing) > chars
    assert composite_run.fit_entry(entry, ReplyBudget(chars=chars)) is entry
    fitted = composite_run.fit_entry(entry, fencing)
    assert [p.result is None for p in fitted.parts or ()] == [False, True]
    assert fitted.cut is not None and (fitted.cut.reason, fitted.cut.dropped) == ("reply_budget", 1)
    assert composite_run._measure(fitted, fencing) <= chars


async def test_an_entry_over_its_share_with_every_result_left_out_is_refused(
    world: World, live: ScriptedReach, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Sent again alone with the `min_reply_chars` it names, under the id its answer
    carries and with the request's `applied` (a deadline past the ceiling here), the call
    answers its entry, every result left out, whatever its parts take then."""
    monkeypatch.setattr(settings, "live_query_deadline_max_s", 30.0)
    request = LiveQueryInput(org=ORG, calls=[_call()], deadline_ms=60_000)
    token = request_id_var.set("r1")
    try:
        with read_envelope.bind_budget(ReplyBudget(chars=900)):
            (entry,) = (await query.handle_live_query(request)).calls
        assert (entry.status, entry.reason) == ("refused", "reply_budget_too_small")
        assert entry.parts is None
        assert entry.composite is not None and entry.composite.receipt is None
        rewrite = entry.rewrite or {}
        assert set(rewrite) == {"min_reply_chars", "bound_by", "text"}
        assert rewrite["bound_by"] == "call" and str(rewrite["min_reply_chars"]) in rewrite["text"]
        # A part whose result the reply does not carry records nothing.
        assert world.recorded == []
        # The parts take longer than they did.
        monkeypatch.setattr(request_work, "ms_since", lambda began: 99_999)
        with read_envelope.bind_budget(ReplyBudget(chars=rewrite["min_reply_chars"])):
            out = await query.handle_live_query(request)
    finally:
        request_id_var.reset(token)
    assert [a.field for a in out.applied] == ["deadline_ms"]
    (served,) = out.calls
    assert (served.id, served.status) == ("c0", "ok") and served.parts is not None
    assert all(p.result is None and p.truncated for p in served.parts)
    assert served.stats is not None and served.stats.elapsed_ms == 99_999


async def test_a_refused_entry_keeps_the_stats_of_the_parts_that_ran(
    world: World, live: ScriptedReach
) -> None:
    """The parts ran before the entry was measured, so the refusal still counts what
    they sent upstream, which the request's ledger row reads."""
    world.rows = [_row(composite_decl(live=True))]

    def sent(model: Any) -> LiveQueryOutput:
        call = _live(model).calls[0]
        stats = LiveCallStats(elapsed_ms=3, upstream_calls=2)
        return LiveQueryOutput(request_id="r", calls=[call.model_copy(update={"stats": stats})])

    world.answers["live.query"] = sent
    with read_envelope.bind_budget(ReplyBudget(chars=900)):
        (entry,) = (await query.handle_live_query(_request(_call()))).calls
    assert (entry.status, entry.reason) == ("refused", "reply_budget_too_small")
    assert entry.stats is not None and entry.stats.upstream_calls == 2


async def test_an_entry_that_fits_is_answered_as_it_ran(world: World) -> None:
    entry = await composite_run.route(ORG, NS, NAME, _call(), reach(), time.monotonic() + 5)
    assert entry.truncated is False and entry.cut is None
    assert entry.composite is not None and entry.composite.name == NAME
    assert len(entry.composite.receipt or "") == 64
    assert entry.stats is not None and entry.stats.upstream_calls == 0
    dumped = entry.model_dump(mode="json")
    assert "truncated" not in dumped["parts"][0]


async def test_kept_parts_record_once_each_and_a_failed_part_records_nothing(
    world: World,
) -> None:
    async def broken(model: Any) -> Any:
        raise RuntimeError("down")

    world.answers["knowledge.query"] = broken
    run = await _run()
    assert world.recorded == []  # held apart until the entry is fitted
    entry = await composite_run.route(ORG, NS, NAME, _call(), reach(), time.monotonic() + 5)
    assert entry.status == "partial"
    assert sorted(name for name, _ in world.recorded) == [
        "knowledge.get",
        "knowledge.get",
        "search.query",
    ]
    assert run.parts is not None


async def test_a_request_that_holds_receipts_takes_the_kept_parts(world: World) -> None:
    with read_receipts.deferring(), read_envelope.bind_budget(ReplyBudget(chars=200_000)):
        await composite_run.route(ORG, NS, NAME, _call(), reach(), time.monotonic() + 5)
        assert world.recorded == []
        await read_receipts.flush_deferred({})
    assert sorted(name for name, _ in world.recorded) == [
        "knowledge.get",
        "knowledge.get",
        "knowledge.query",
        "search.query",
    ]


async def test_a_receipt_a_kept_part_cannot_commit_refuses_the_call(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def refused(*_: Any, **__: Any) -> None:
        raise receipt_commit.refused(read_receipts.RECEIPTS, receipt_commit.BEHIND)

    monkeypatch.setattr(read_receipts, "_commit_answer", refused)
    with pytest.raises(receipt_commit.ReceiptsUnavailable):
        await composite_run.route(ORG, NS, NAME, _call(), reach(), time.monotonic() + 5)


# ---- live parts through live.query's own handler


class Rows:
    """A live engine that answers each leg `rows` rows of its operation's columns, or never
    while `hang` is set, recording each statement's query id and each cancel."""

    def __init__(self) -> None:
        self.rows = 1
        self.hang = False
        self.query_ids: list[str] = []
        self.cancelled = 0

    async def __call__(self, leg: Leg, ctx: LegContext, /) -> EngineAnswer:
        await upstream_draw.draw()
        self.query_ids.append(statement_id(ctx, "run"))
        if self.hang:
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                self.cancelled += 1
                raise
        assert leg.operation is not None
        builder = jsonrows.TableBuilder(
            leg.operation.columns,
            fields=leg.fields,
            max_bytes=1 << 20,
            max_rows=None,
            reserve=broker.reserve_result_bytes,
        )
        for i in range(self.rows):
            builder.add([f"2026-01-{1 + i % 28:02d}", i])
        return EngineAnswer(
            table=builder.build(exact=True),
            bytes=builder.bytes,
            stats=LegStats(elapsed_ms=1, upstream_calls=1),
            as_of=datetime(2026, 1, 1, tzinfo=UTC),
        )


def _two_live() -> dict[str, Any]:
    """BLOCKER_FIXES with two live parts on one operation of one registration, each with
    its own parameters, which bind nothing and so join the first wave."""
    raw = composite_decl()
    for service in ("api", "web"):
        request = {"op": f"{NS}/docs/daily", "params": {"service": service}}
        raw["parts"].append({"id": service, "kind": "live", "request": request})
    return raw


@pytest.fixture
def real_live(world: World, monkeypatch: pytest.MonkeyPatch) -> Rows:
    """Every live part through `live.query`'s own handler and the broker, over the
    ClickHouse registration `docs` of `eng`, answered by a `Rows` engine."""
    reg = clickhouse_registration("docs", namespace=NS)
    op = ch_operation()
    engine = Rows()

    async def head(org: str, namespace: str, name: str, *, fresh: bool = False) -> Any:
        return reg if (namespace, name) == (NS, "docs") else None

    async def active_spec(r: Any) -> Spec:
        return Spec(r.active_spec, r.namespace, r.source_name, {op.id: op})

    async def no_namespaces(org: str, *, limit: int, ch: Any = None) -> list[str]:
        return []

    monkeypatch.setattr(registrations, "head", head)
    monkeypatch.setattr(registrations, "active_spec", active_spec)
    monkeypatch.setattr(sources, "ready_namespaces", no_namespaces)
    monkeypatch.setattr(
        query.engines,
        "adapter",
        lambda e: SimpleNamespace(runner=engine) if e == "clickhouse" else None,
    )
    monkeypatch.setattr(query, "current_auth", lambda: None)
    monkeypatch.setattr(broker, "request_reach", lambda auth: reach())
    audit_rows(monkeypatch)
    ops = registry.OPERATIONS_BY_NAME
    ops["live.query"] = replace(ops["live.query"], handler=query.handle_live_query)
    world.rows = [_row(_two_live())]
    return engine


async def test_two_live_parts_on_one_registration_send_distinct_query_ids(
    real_live: Rows,
) -> None:
    token = request_id_var.set("r1")
    try:
        parts = _parts(await _run())
    finally:
        request_id_var.reset(token)
    await drained()
    assert (parts["api"].status, parts["web"].status) == ("ok", "ok")
    assert len(real_live.query_ids) == 2 and len(set(real_live.query_ids)) == 2
    assert all(q.startswith("loom_r1_") for q in real_live.query_ids)


async def test_a_live_part_whose_leg_hangs_is_cut_off_and_its_leg_cancelled(
    real_live: Rows,
) -> None:
    real_live.hang = True
    began = time.monotonic()
    parts = _parts(await _run(seconds=0.8))
    assert time.monotonic() - began < 0.8 + 0.2
    await drained()
    for live in ("api", "web"):
        assert (parts[live].status, parts[live].reason) == ("cut_off", "deadline")
    assert real_live.cancelled == 2
    assert parts["blockers"].status == "ok"


async def test_a_live_part_cut_to_its_share_stores_no_handle(
    real_live: Rows, monkeypatch: pytest.MonkeyPatch
) -> None:
    stored: list[Any] = []

    async def store_handles(*a: Any, **kw: Any) -> Any:
        stored.append(a)
        raise AssertionError("a live part stores no handle")

    monkeypatch.setattr(handles, "store", store_handles)
    real_live.rows = 400
    with read_envelope.bind_budget(ReplyBudget(chars=12_000)):
        parts = _parts(await _run())
    await drained()
    assert stored == []
    for live in ("api", "web"):
        result = parts[live].result
        assert result is not None and result["truncated"] is True
        assert "handle" not in result and not (result.get("cut") or {}).get("next")


# ---- through live.query


@pytest.fixture
def live(world: World, monkeypatch: pytest.MonkeyPatch) -> ScriptedReach:
    """`live.query` for a caller who reads every namespace, with no close matches."""
    who = reach()

    async def no_namespaces(org: str, *, limit: int, ch: Any = None) -> list[str]:
        return []

    monkeypatch.setattr(query, "current_auth", lambda: None)
    monkeypatch.setattr(broker, "request_reach", lambda auth: who)
    monkeypatch.setattr(sources, "ready_namespaces", no_namespaces)
    monkeypatch.setattr(query, "_ROUTERS", {"composite": composite_run.route})
    return who


def _request(*calls: LiveCallIn) -> LiveQueryInput:
    return LiveQueryInput(org=ORG, calls=list(calls))


def test_the_knowledge_plane_routes_composite_calls() -> None:
    import server.knowledge.app.composites  # noqa: F401  # registers the router on import

    assert query._ROUTERS[dom.COMPOSITE_SEGMENT] is composite_run.route


async def test_a_composite_call_answers_in_its_place_with_its_parts(
    world: World, live: ScriptedReach
) -> None:
    second = LiveCallIn(id="mine", op=f"{NS}/composite/{NAME}", params={"topic": "x"})
    out = await query.handle_live_query(_request(_call(), second))
    assert [(c.id, c.op, c.status) for c in out.calls] == [
        ("c0", f"{NS}/composite/{NAME}", "ok"),
        ("mine", f"{NS}/composite/{NAME}", "ok"),
    ]
    first = out.calls[0]
    assert first.composite is not None and first.composite.digest == world.rows[0].digest
    assert [p.id for p in first.parts or ()] == ["blockers", "branches", "fixes", "lines"]
    assert first.params == {"topic": "crash"} and out.calls[1].params == {"topic": "x"}


async def test_a_composite_the_caller_cannot_run_answers_as_a_missing_operation(
    world: World, live: ScriptedReach, monkeypatch: pytest.MonkeyPatch
) -> None:
    world.rows = [_row(state="pending")]
    calls = (
        _call(),
        LiveCallIn(op=f"{NS}/composite/{NAME}", estimate_only=True),
        LiveCallIn(op=f"{NS}/composite/{NAME}", max_rows=5),
    )
    routed = (await query.handle_live_query(_request(*calls))).calls
    monkeypatch.setattr(query, "_ROUTERS", {})
    missing = (await query.handle_live_query(_request(*calls))).calls
    assert routed == missing
    assert {(c.status, c.reason) for c in routed} == {("not_found", "unknown_operation")}
    assert world.seen == {}


async def test_a_refused_composite_call_names_what_to_fix_as_a_live_operation_does(
    world: World, live: ScriptedReach
) -> None:
    op = f"{NS}/composite/{NAME}"
    out = await query.handle_live_query(
        _request(
            _call(topic=5),
            LiveCallIn(op=op),
            _call(topic="a", n=1),
            LiveCallIn(op=op, estimate_only=True),
            LiveCallIn(op=op, params={"topic": "a"}, max_rows=5),
        )
    )
    typed, absent, unknown, estimate, rows = out.calls
    for call in (typed, absent, unknown, rows):
        assert (call.status, call.reason) == ("refused", "param_invalid")
        assert set(call.rewrite or {}) == {"param", "schema", "value", "text"}
        assert call.parts is None and call.composite is not None
    assert typed.rewrite is not None and typed.rewrite["schema"]["type"] == "string"
    assert (typed.rewrite["param"], typed.rewrite["value"]) == ("topic", 5)
    assert absent.rewrite is not None and (absent.rewrite["param"], absent.rewrite["value"]) == (
        "topic",
        None,
    )
    assert unknown.rewrite is not None
    assert (unknown.rewrite["param"], unknown.rewrite["schema"]) == ("n", None)
    assert rows.rewrite is not None and (rows.rewrite["param"], rows.rewrite["schema"]) == (
        "max_rows",
        None,
    )
    assert (estimate.status, estimate.reason) == ("refused", "estimate_unsupported")
    assert set(estimate.rewrite or {}) == {"text"}
    assert world.seen == {}


async def test_the_reply_fits_its_budget_with_every_call_in_it(
    world: World, live: ScriptedReach
) -> None:
    def long_backports(model: Any) -> Out:
        out = _fetch(model)
        if "backport" in model.links.relations:
            out.items = [{**i, "title": "x" * 6_000} for i in out.items]
        return out

    world.answers["knowledge.get"] = long_backports
    with read_envelope.bind_budget(ReplyBudget(chars=16_000)):
        out = await query.handle_live_query(_request(_call(), _call(topic="other")))
    assert units.reply_chars(out.model_dump(mode="json")) <= 16_000
    assert [(c.status, c.truncated) for c in out.calls] == [("ok", True), ("ok", True)]


async def test_a_composite_call_whose_parts_answered_items_is_no_empty_result(
    world: World, live: ScriptedReach
) -> None:
    """The reply's coverage counts the items a composite call's parts answered as its
    leg's hits, so a call that found some reads as no empty result."""
    out = await query.handle_live_query(_request(_call()))
    (call,) = out.calls
    assert call.status == "ok" and call.coverage is not None
    found = sum(leg.hits or 0 for leg in call.coverage.legs)
    assert out.coverage is not None and [leg.hits for leg in out.coverage.legs] == [found]
    assert found > 0 and out.coverage.complete is True
    assert ABSENCE_SENTENCE not in out.coverage.summary


# A fetch of the items a part answered, bound to its `column:<name>`.
def _notes(source: str, column: str) -> dict[str, Any]:
    return {
        "id": "notes",
        "kind": "fetch",
        "request": {"links": {"relations": ["fixed_by"], "direction": "out", "depth": 1}},
        "bindings": [{"path": "items[].source_uri", "part": source, "select": f"column:{column}"}],
    }


def _timed_out(model: Any) -> Any:
    raise TimeoutError  # a timer of the handler's own


def _search_timed_out(model: Any) -> Out:
    legs = [{"leg": "memory", "state": "unavailable", "reason": "timeout"}]
    coverage = {"complete": False, "legs": legs}
    return Out.model_validate({**_search(model).model_dump(), "coverage": coverage})


def _search_audience_then_timed_out(model: Any) -> Out:
    """A search whose memory leg the audience cut, ahead of a leg that timed out on its own,
    so the part's one reason reads `audience` while its coverage names the timeout."""
    legs = [
        LegCoverage(leg="memory", state="partial", reason="audience"),
        LegCoverage(leg="knowledge", state="unavailable", reason="timeout"),
    ]
    coverage = read_envelope.present_coverage(legs, empty=False, view="summary")
    return Out.model_validate({**_search(model).model_dump(), "coverage": coverage})


def _search_for_audience(*sources: SourceCoverage) -> Callable[[Any], Out]:
    """A search whose memory leg the audience cut and whose knowledge leg it searched
    whole, drawing on `sources`, so the part's one reason reads `audience` either way."""

    def answer(model: Any) -> Out:
        legs = [
            LegCoverage(leg="memory", state="partial", reason="audience"),
            LegCoverage(leg="knowledge", state="searched"),
        ]
        coverage = read_envelope.present_coverage(
            legs, sources=sources, empty=False, view="summary"
        )
        return Out.model_validate({**_search(model).model_dump(), "coverage": coverage})

    return answer


def _search_withheld_for_audience(model: Any) -> Out:
    """A search that searched every leg and withheld one copy for the audience, so the
    part reads `partial` with no reason while the audience alone kept it from complete."""
    legs = [
        LegCoverage(leg="memory", state="searched"),
        LegCoverage(leg="knowledge", state="searched"),
    ]
    coverage = read_envelope.present_coverage(
        legs, withheld={"audience": 1}, empty=False, view="summary"
    )
    return Out.model_validate({**_search(model).model_dump(), "coverage": coverage})


PARTLY = "Partly searched: live source eng/composite/blocker_fixes."


@pytest.mark.parametrize(
    ("parts", "answers", "leg", "summary"),
    [
        pytest.param(lambda ps: ps[-1:], {}, ("skipped", "audience"), "", id="cut_part_alone"),
        pytest.param(lambda ps: ps, {}, ("partial", "audience"), "", id="others_answered"),
        pytest.param(
            lambda ps: [*ps, _notes("status", "title")],
            {},
            ("partial", "audience"),
            "",
            id="reads_the_cut_part",
        ),
        pytest.param(
            lambda ps: [*ps, _notes("branches", "url")],
            {},
            ("partial", None),
            PARTLY,
            id="column_not_answered",
        ),
        pytest.param(
            lambda ps: ps,
            {"knowledge.query": _timed_out},
            ("partial", None),
            PARTLY,
            id="unavailable",
        ),
        pytest.param(
            lambda ps: ps,
            {"search.query": _search_timed_out},
            ("partial", None),
            PARTLY,
            id="search_partial",
        ),
        pytest.param(
            lambda ps: ps,
            {"search.query": _search_audience_then_timed_out},
            ("partial", None),
            PARTLY,
            id="search_partial_for_audience_and_timeout",
        ),
        pytest.param(
            lambda ps: ps,
            {"search.query": _search_for_audience()},
            ("partial", "audience"),
            "",
            id="search_partial_for_audience_alone",
        ),
        pytest.param(
            lambda ps: ps,
            {"search.query": _search_withheld_for_audience},
            ("partial", "audience"),
            "",
            id="search_withheld_for_audience_alone",
        ),
        pytest.param(
            lambda ps: ps,
            {
                "search.query": _search_for_audience(
                    SourceCoverage(name="wiki", kind="web", state="behind")
                )
            },
            ("partial", None),
            PARTLY,
            id="search_partial_for_audience_and_a_source_behind",
        ),
    ],
)
async def test_under_an_audience_a_composite_reply_leg_reads_audience_when_the_cut_alone_kept_it(
    world: World,
    live: ScriptedReach,
    monkeypatch: pytest.MonkeyPatch,
    parts: Callable[[list[Any]], list[Any]],
    answers: dict[str, Callable[[Any], Any]],
    leg: tuple[str, str | None],
    summary: str,
) -> None:
    """Under an audience that narrows the read, the audience cut a composite's live part.
    Fails when the call's leg in the reply's coverage reads `audience` beside a part that
    failed on its own (a part skipped for a column that a part that answered does not
    have, or a search part read partly for its own timeout or a source that is not
    current, a leg the audience cut ahead of it included), which keeps that failure out
    of the summary; when it does not read `audience` where the cut alone kept the call
    from `ok`, a part that reads from the cut part or a search part the audience alone
    read partly or withheld a copy from included; when the cut is not counted under
    `withheld["audience"]`, so `asker_note` says nothing beside a failed part; or when the
    summary names the cut or its count."""
    decl = composite_decl(live=True)
    decl["parts"][-1]["request"]["op"] = "ops/docs/recent"
    decl["parts"] = parts(decl["parts"])
    world.rows = [_row(decl)]
    world.answers |= answers

    async def row_reach(org: str, namespace: str, role: Any = None) -> bool:
        return True

    monkeypatch.setattr(authz, "row_reach", row_reach)
    live.verdicts["ops"], live.narrowed = False, True
    with auth_reach.bound(GROUP):
        out = await query.handle_live_query(_request(_call()))
    assert out.coverage is not None
    legs = [(c.leg, c.state, c.reason) for c in out.coverage.legs]
    assert legs == [(f"live:{NS}/composite/{NAME}", *leg)]
    assert out.coverage.withheld == {"audience": 1}
    assert out.coverage.summary == f"{summary} {ABSENCE_SENTENCE}".lstrip()
    assert asker_note(out.model_dump(mode="json")) == WITHHELD_FOR_AUDIENCE


async def test_a_receipt_a_kept_part_cannot_commit_refuses_the_request(
    world: World, live: ScriptedReach, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def refused(*_: Any, **__: Any) -> None:
        raise receipt_commit.refused(read_receipts.RECEIPTS, receipt_commit.BEHIND)

    monkeypatch.setattr(read_receipts, "_commit_answer", refused)
    with pytest.raises(receipt_commit.ReceiptsUnavailable):
        await query.handle_live_query(_request(_call()))


async def test_a_router_that_fails_stops_the_legs_beside_it_first(
    world: World, live: ScriptedReach, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A router whose kept part cannot commit its receipts beside a leg that never
    answers: the leg is cancelled before `live.query` raises, and the rows it reserved are
    given back with the request's lease."""
    blocked, stopped = asyncio.Event(), asyncio.Event()

    async def run(legs: Any, deadline: float, who: Any) -> list[Any]:
        assert broker.reserve_result_bytes(1_000)
        blocked.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            stopped.set()
            raise
        return []

    async def refused(*_: Any, **__: Any) -> None:
        await blocked.wait()
        raise receipt_commit.refused(read_receipts.RECEIPTS, receipt_commit.BEHIND)

    held = broker._RESULTS.reserved
    monkeypatch.setattr(broker, "run", run)
    monkeypatch.setattr(read_receipts, "_commit_answer", refused)
    with pytest.raises(receipt_commit.ReceiptsUnavailable):
        await query.handle_live_query(_request(_call()))
    assert stopped.is_set()
    assert broker._RESULTS.reserved == held

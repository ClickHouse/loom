"""A composite read's call (`server.knowledge.app.composite_run`) over fake ops: the
parts run in their waves, each through its op's input model and handler, bound to the
parameters and to what earlier parts answered; each part answers its own status and
reason while the others return; a part out of the caller's reach equals a part in a
namespace that does not exist; the entry fits the call's share of the reply budget; only
a part whose result the entry keeps records its read receipts; and through `live.query` a
composite the caller cannot run answers as a missing operation."""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field, replace
from typing import Any

import pytest
from pydantic import BaseModel, ConfigDict

from server.code.domain import units
from server.core import read_envelope
from server.core.datetimes import naive_utc_now_ms
from server.core.errors import LimitExceededError, NotFoundError, ValidationError
from server.core.read_envelope import ReplyBudget
from server.identity.app.policy_gate import PolicyForbiddenError
from server.identity.domain import read_scope
from server.identity.domain.policy_rules import PolicyDecision
from server.knowledge.app import composite_run
from server.knowledge.domain import composites as dom
from server.knowledge.store import composites as store
from server.live.api.models import LiveCallIn, LiveCallResult, LiveQueryInput, LiveQueryOutput
from server.live.app import broker, query
from server.live.store import sources
from server.memory.app import read_receipts, receipt_commit
from server.operations import registry
from tests.fixtures.composite_decl import LIVE_OP, WAVES, composite_decl
from tests.fixtures.live.registrations import ScriptedReach, reach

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
    monkeypatch.setattr(composite_run, "gate", gate)
    monkeypatch.setattr(composite_run, "kept_labels", lambda: None)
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


async def test_the_entry_fits_its_share_the_last_result_left_out_first(world: World) -> None:
    def long_backports(model: Any) -> Out:
        out = _fetch(model)
        if "backport" in model.links.relations:
            out.items = [{**i, "title": "x" * 3_000} for i in out.items]
        return out

    world.answers["knowledge.get"] = long_backports
    budget = ReplyBudget(chars=8_000)
    with read_envelope.bind_budget(budget):
        entry = await composite_run.route(ORG, NS, NAME, _call(), reach(), time.monotonic() + 5)
    assert units.text_block_chars(entry.model_dump(mode="json"), budget) <= 8_000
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


async def test_a_receipt_a_kept_part_cannot_commit_refuses_the_request(
    world: World, live: ScriptedReach, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def refused(*_: Any, **__: Any) -> None:
        raise receipt_commit.refused(read_receipts.RECEIPTS, receipt_commit.BEHIND)

    monkeypatch.setattr(read_receipts, "_commit_answer", refused)
    with pytest.raises(receipt_commit.ReceiptsUnavailable):
        await query.handle_live_query(_request(_call()))

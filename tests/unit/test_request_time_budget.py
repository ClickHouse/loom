"""A request's budget, its ledger row's `latency_ms` and `budget.violated` count from the
outermost ASGI layer, so time spent in middleware before the handler is inside them, and
`loom.event_loop.lag_ms` reports how late the loop runs a ready callback."""

from __future__ import annotations

import asyncio
import time
from typing import Any

import pytest

import server.transport._common as common
import server.transport.mcp_outcome as mcp_outcome
from server.core import request_work
from server.observability import budgets, ledger, loop_lag, metrics_gauges
from server.settings.catalog import OP_BUDGETS_P99_MS
from server.transport import gates, mcp_call
from server.transport import http as http_mod
from server.transport import mcp as mcp_mod
from server.transport.request_scope import HTTPApplication
from tests.unit.mcp_probe import FLAT_PATH, FLAT_TOOL, serve_probe

_DELAY_S = 0.06
# The probe serves with `gates.admitted` stubbed; the gate-wait tests put it back.
_ADMITTED = gates.admitted


class _Delay:
    """A middleware that holds every request before passing it on."""

    def __init__(self, app: Any) -> None:
        self.app = app

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        if scope["type"] == "http":
            await asyncio.sleep(_DELAY_S)
        await self.app(scope, receive, send)


@pytest.fixture
def rows(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """The probe op on both transports with a 50 ms budget, recording each ledger row's
    latency and each budget violation."""
    probe = serve_probe(monkeypatch)
    monkeypatch.setitem(OP_BUDGETS_P99_MS, "test.refusal_probe", 50)
    seen: dict[str, Any] = {"latency": [], "violations": [], "tokens": probe["tokens"]}

    def _http_row(op: Any, request_id: str, raw_body: Any, latency_ms: int, **_: Any) -> None:
        seen["latency"].append(latency_ms)

    def _mcp_row(op_name: str, arguments: Any, latency_ms: int, **_: Any) -> None:
        seen["latency"].append(latency_ms)

    async def _violation(**kw: Any) -> None:
        seen["violations"].append(kw["elapsed_ms"])

    monkeypatch.setattr(http_mod, "_emit_event", _http_row)
    monkeypatch.setattr(mcp_outcome, "_emit_mcp_event", _mcp_row)
    monkeypatch.setattr(common, "emit_budget_violation", _violation)
    return seen


def _timing(header: str) -> dict[str, int]:
    metrics = (part.strip().split(";") for part in header.split(","))
    return {name: int(params[0].removeprefix("dur=")) for name, *params in metrics}


def test_a_delay_in_middleware_before_dispatch_counts_in_the_http_budget(
    rows: dict[str, Any],
) -> None:
    from fastapi.testclient import TestClient

    app = HTTPApplication()
    app.add_middleware(_Delay)
    app.include_router(http_mod.build_router())
    r = TestClient(app).post(
        FLAT_PATH, json={"org": "acme", "namespace": "n"}, headers={"Authorization": "Bearer alice"}
    )
    assert r.status_code == 200, r.text
    (latency,) = rows["latency"]
    assert latency >= _DELAY_S * 1000
    (violation,) = rows["violations"]
    assert violation == latency
    # `app` is what the budget counts; the handler's own span is a part of it.
    timing = _timing(r.headers["Server-Timing"])
    assert timing["app"] == latency and timing["app"] >= timing["handler"] + _DELAY_S * 1000


async def test_a_wait_before_an_mcp_call_counts_in_its_budget(rows: dict[str, Any]) -> None:
    params = {"name": FLAT_TOOL, "arguments": {"org": "acme", "namespace": "n"}}
    with request_work.http_owner({}):
        await asyncio.sleep(_DELAY_S)
        out = await mcp_call._call_tool(1, params, auth=rows["tokens"]["alice"])
    assert out["result"]["isError"] is False, out
    (latency,) = rows["latency"]
    assert latency >= _DELAY_S * 1000
    assert rows["violations"] == [latency]


def test_a_restricted_access_audit_wait_does_not_count_against_the_op(
    rows: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The audit row of a restricted namespace is a wait the op's usual call does not
    make: it counts in the request's latency, and its budget gains it."""
    from fastapi.testclient import TestClient

    async def _audited(*_: Any, **__: Any) -> bool:
        await asyncio.sleep(_DELAY_S)
        return True

    async def _registered(*_: Any, **__: Any) -> None:
        return None

    monkeypatch.setattr(gates, "admitted", _ADMITTED)
    monkeypatch.setattr("server.identity.app.restricted_access.note_restricted_access", _audited)
    monkeypatch.setattr(
        "server.identity.app.namespace_autoregister.maybe_autoregister", _registered
    )
    app = HTTPApplication()
    app.include_router(http_mod.build_router())
    r = TestClient(app).post(
        FLAT_PATH, json={"org": "acme", "namespace": "n"}, headers={"Authorization": "Bearer alice"}
    )
    assert r.status_code == 200, r.text
    (latency,) = rows["latency"]
    assert latency >= _DELAY_S * 1000
    assert rows["violations"] == []


async def test_a_history_policy_wait_does_not_count_against_the_op(
    rows: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    async def _policy(*_: Any, **__: Any) -> None:
        await asyncio.sleep(_DELAY_S)

    monkeypatch.setattr("server.identity.app.policy_gate.gate", _policy)
    params = {"name": FLAT_TOOL, "arguments": {"org": "acme", "namespace": "n"}}
    with request_work.http_owner({}):
        out = await mcp_call._call_tool(1, params, auth=rows["tokens"]["alice"])
    assert out["result"]["isError"] is False, out
    (latency,) = rows["latency"]
    assert latency >= _DELAY_S * 1000
    assert rows["violations"] == []


async def test_the_ledger_budget_gains_the_gates_waits() -> None:
    request_work.begin()  # in this test's own task, so the bag goes with it
    budget = common.sli_columns("memory.get", "mcp")["budget_ms"]
    request_work.note_gate_wait(time.perf_counter() - _DELAY_S)
    assert common.sli_columns("memory.get", "mcp")["budget_ms"] >= budget + _DELAY_S * 1000
    # An override of 0 still makes every request slow.
    assert budgets.judged_budget_ms("memory.get", 0) == 0


async def test_an_interrupted_call_is_timed_from_the_requests_start(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen: list[int] = []
    monkeypatch.setattr(ledger, "emit_agent_event", lambda **kw: seen.append(kw["latency_ms"]))
    with request_work.http_owner({}), pytest.raises(RuntimeError):
        await asyncio.sleep(_DELAY_S)
        request_work.begin().mirror_marked = True  # owes its row
        with ledger.required_call_exit(
            op_name="knowledge.download", identity={}, request_id="r", run_id="", transport="http"
        ):
            raise RuntimeError("the client went away")
    (latency,) = seen
    assert latency >= _DELAY_S * 1000


async def test_a_later_batch_entry_is_timed_from_its_own_start() -> None:
    """The first entry carries the wait before the batch; a later one does not carry the
    entries before it."""
    seen: list[float] = []

    async def dispatch(req: dict[str, Any]) -> dict[str, Any]:
        await asyncio.sleep(0.2 if req["id"] == 1 else 0)
        seen.append(time.perf_counter() - request_work.request_began())
        return {"jsonrpc": "2.0", "id": req["id"], "result": {}}

    batch = [{"jsonrpc": "2.0", "id": i, "method": "ping"} for i in (1, 2)]
    with request_work.http_owner({}):
        await asyncio.sleep(_DELAY_S)
        await mcp_mod._dispatch_batch(batch, dispatch)
    first, second = seen
    assert first >= 0.2 + _DELAY_S
    assert second < 0.2


async def test_the_first_entry_that_runs_carries_the_time_before_the_batch() -> None:
    """An entry refused for its framing runs nothing, so the one after it is the first."""
    seen: list[float] = []

    async def dispatch(req: dict[str, Any]) -> dict[str, Any]:
        seen.append(time.perf_counter() - request_work.request_began())
        return {"jsonrpc": "2.0", "id": req["id"], "result": {}}

    live = {"name": "loom_op", "arguments": {"op": "knowledge.source.live", "arguments": {}}}
    batch = [
        {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": live},
        {"jsonrpc": "2.0", "id": 2, "method": "ping"},
    ]
    with request_work.http_owner({}):
        await asyncio.sleep(_DELAY_S)
        answers = await mcp_mod._dispatch_batch(batch, dispatch)
    assert [a["id"] for a in answers] == [1, 2] and "error" in answers[0]
    (ran,) = seen
    assert ran >= _DELAY_S


def test_a_request_made_inside_another_counts_from_its_own_start() -> None:
    """The assistant calls its tools through the app in process: each tool call is a
    request of its own, not part of the answer that made it."""
    with request_work.http_owner({}):
        outer = request_work.request_began()
        with request_work.http_owner({}):
            assert request_work.request_began() > outer
        assert request_work.request_began() == outer


def test_outside_an_http_request_the_time_starts_now() -> None:
    before = time.perf_counter()
    assert request_work.request_began() >= before
    request_work.restart_request_clock()  # no HTTP request: nothing to restart
    assert request_work.request_began() >= before


def _hold_the_loop(seconds: float) -> None:
    # A busy callback, as a CPU-bound handler step is: nothing else on the loop runs.
    deadline = time.perf_counter() + seconds
    while time.perf_counter() < deadline:
        pass


async def test_the_lag_gauge_reports_a_blocked_loops_overshoot() -> None:
    gauges: dict[str, Any] = {}

    class _Meter:
        def create_observable_gauge(self, *, name: str, callbacks: list[Any], **_: Any) -> None:
            gauges[name] = callbacks

    metrics_gauges._register_process_gauges(_Meter())
    (reading,) = gauges["loom.event_loop.lag_ms"]
    reading(None)  # drops what an earlier sample left
    sampler = asyncio.create_task(loop_lag.run(interval_s=0.01))
    try:
        await asyncio.sleep(0.05)
        _hold_the_loop(0.2)
        await asyncio.sleep(0.05)
    finally:
        sampler.cancel()
    (point,) = reading(None)
    assert point.value >= 150
    # Each export reports the worst since the one before; no sample since, no point.
    assert reading(None) == []


async def test_the_sampler_runs_only_where_metrics_are_exported(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.observability import otel

    def samplers() -> list[asyncio.Task[Any]]:
        return [t for t in asyncio.all_tasks() if t.get_name() == "loom-event-loop-lag"]

    monkeypatch.setattr(otel, "metrics_on", lambda: False)
    async with loop_lag.sampling():
        assert samplers() == []
    monkeypatch.setattr(otel, "metrics_on", lambda: True)
    async with loop_lag.sampling():
        (sampler,) = samplers()
        assert not sampler.done()
    assert sampler.cancelled()

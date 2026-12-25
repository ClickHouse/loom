"""Each entry point opens exactly one trace root, which names its origin when it starts;
every other root a process exports is marked and counted as an orphan, and work that can
touch private sources exports no span at all. The chat route's root:
`test_trace_roots_chat.py`."""

from __future__ import annotations

import ast
import asyncio
import time
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from opentelemetry import context, trace
from opentelemetry.instrumentation.httpx import HTTPXClientInstrumentor
from opentelemetry.trace import NonRecordingSpan, SpanContext, SpanKind, TraceFlags

from server.core.diagnostics import private_work
from server.observability import invocation, otel, roots
from server.workers import status
from tests.fixtures.live.audit import audit_rows
from tests.fixtures.live.engine import ScriptedEngine
from tests.fixtures.live.registrations import leg, reach, registration
from tests.fixtures.span_capture import Capture, capture
from tests.unit.test_http_idempotency_after_auth import BODY
from tests.unit.test_http_idempotency_after_auth import client as client
from tests.unit.test_invocation import capture_lookups as capture_lookups
from tests.unit.test_invocation import grant_consent as grant_consent

ROOT = Path(__file__).resolve().parents[2]
_SAMPLED = TraceFlags(TraceFlags.SAMPLED)


def _mcp_app(monkeypatch: pytest.MonkeyPatch) -> FastAPI:
    from server.settings import settings
    from server.transport import mcp

    monkeypatch.setattr(settings, "identity_provider", "single-user")
    app = FastAPI()
    mcp.attach(app)
    return app


def _tool_call(request_id: Any, name: str = "loom_op") -> dict[str, Any]:
    return {
        "jsonrpc": "2.0",
        "id": request_id,
        "method": "tools/call",
        "params": {"name": name, "arguments": {"op": "help"}},
    }


def _envelopes(cap: Capture) -> list[Any]:
    return [s for s in cap.roots() if s.kind is SpanKind.SERVER]


# --- entry points ----------------------------------------------------------------------


def test_an_http_op_has_one_root_beside_its_envelope(
    monkeypatch: pytest.MonkeyPatch, client: Any, capture_lookups: Any
) -> None:
    http_client, _rows, _ran = client
    with capture(monkeypatch, http_client.app) as cap:
        response = http_client.post(
            "/v1/memory.unlock", json=BODY, headers={"Authorization": "Bearer alice"}
        )
    assert response.status_code == 200
    (root,) = cap.unit_roots()
    (envelope,) = _envelopes(cap)
    assert (root.name, root.attributes["loom.root"]) == ("loom.http", "http")
    assert sorted(s.name for s in cap.roots()) == sorted([root.name, envelope.name])
    assert cap.orphans() == [] and roots.orphan_roots_last_hour() == 0


def test_an_mcp_call_carries_the_conventions_mcp_attributes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app = _mcp_app(monkeypatch)
    with capture(monkeypatch, app) as cap, TestClient(app) as http:
        r = http.post("/mcp", json=_tool_call(7), headers={"Mcp-Session-Id": "session-1"})
    assert r.status_code == 200 and not r.json()["result"]["isError"]
    (root,) = cap.unit_roots()
    assert root.name == "mcp.tool"
    assert {k: root.attributes.get(k) for k in _MCP_KEYS} == {
        "loom.root": "mcp",
        "mcp.method.name": "tools/call",
        "gen_ai.operation.name": "execute_tool",
        "gen_ai.tool.name": "loom_op",
        "jsonrpc.request.id": "7",
        "mcp.session.id": "session-1",
    }
    assert cap.orphans() == []


_MCP_KEYS = (
    "loom.root",
    "mcp.method.name",
    "gen_ai.operation.name",
    "gen_ai.tool.name",
    "jsonrpc.request.id",
    "mcp.session.id",
)


def test_an_id_or_session_that_could_carry_text_stays_off_the_root(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app = _mcp_app(monkeypatch)
    with capture(monkeypatch, app) as cap, TestClient(app) as http:
        http.post("/mcp", json=_tool_call("x" * 200), headers={"Mcp-Session-Id": "a b"})
        http.post("/mcp", json=_tool_call(8, name="not-a-real-tool"))
    long_id, unknown = cap.unit_roots("mcp")
    assert "jsonrpc.request.id" not in long_id.attributes
    assert "mcp.session.id" not in long_id.attributes
    # A tool no registry entry resolved names no tool.
    assert "gen_ai.tool.name" not in unknown.attributes
    assert unknown.attributes["jsonrpc.request.id"] == "8"


def test_each_call_of_a_batch_has_its_own_root_and_trace(monkeypatch: pytest.MonkeyPatch) -> None:
    app = _mcp_app(monkeypatch)
    batch = [_tool_call(1), {"jsonrpc": "2.0", "id": 2, "method": "ping"}, _tool_call(3)]
    with capture(monkeypatch, app) as cap, TestClient(app) as http:
        assert http.post("/mcp", json=batch).status_code == 200
    calls = cap.unit_roots("mcp")
    assert len(calls) == 2
    assert len({s.context.trace_id for s in calls}) == 2
    assert len(_envelopes(cap)) == 1 and len(cap.roots()) == 3
    assert cap.orphans() == []


def test_a_worker_pass_is_one_root_over_what_it_opens(monkeypatch: pytest.MonkeyPatch) -> None:
    with capture(monkeypatch) as cap:
        with status.record_pass("probe"):
            with otel.traced("inner"):
                pass
    (root,) = cap.roots()
    (inner,) = cap.named("inner")
    assert (root.name, root.attributes["loom.root"]) == ("worker.probe.pass", "worker")
    assert inner.parent.span_id == root.context.span_id
    assert cap.orphans() == []


async def test_an_untraced_pass_exports_nothing_it_opens(monkeypatch: pytest.MonkeyPatch) -> None:
    def answer(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200)

    with capture(monkeypatch) as cap:
        async with httpx.AsyncClient(transport=httpx.MockTransport(answer)) as http:
            HTTPXClientInstrumentor.instrument_client(http, tracer_provider=cap.provider)
            with status.record_pass("probe", trace_pass=False):
                with otel.traced("inner"):
                    pass
                trace.get_tracer("loom.handlers").start_span("bare").end()
                await http.get("https://upstream.example.com/items")
            # The same request outside the pass is exported: the client is instrumented.
            await http.get("https://upstream.example.com/items")
    assert [s.kind for s in cap.spans()] == [SpanKind.CLIENT]
    assert cap.orphans() == cap.spans()  # an outbound call alone is an orphan root


# --- a call that outlives its block -------------------------------------------------


def test_an_open_call_ends_once_and_a_client_that_left_has_no_outcome(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from starlette.requests import ClientDisconnect

    with capture(monkeypatch) as cap:
        call = invocation.open_call(
            "assistant.chat", {}, "assistant.ask", origin="chat", transport="http"
        )
        with call.current() as span:
            assert trace.get_current_span() is span
            assert invocation.call_transport() == "http"
        assert span.is_recording()  # leaving the block never ends it
        call.end(ClientDisconnect())
        call.end(None)
    (root,) = cap.spans()
    assert "loom.call.outcome" not in root.attributes
    assert root.attributes["loom.root"] == "chat"


# --- queues and background work --------------------------------------------------------


async def _drain(queue: Any, item: Any) -> None:
    q = queue.ensure()
    q.put_nowait(item)
    await asyncio.wait_for(q.join(), timeout=5)
    await queue.stop_worker()
    queue.reset()


async def _generation(_item: Any) -> None:
    from server.observability import genai

    with genai.generation_span(provider="fake", model="judge-model"):
        pass


@pytest.mark.parametrize(
    ("module", "name"),
    [
        ("server.observability.retrieval_judge", "retrieval-judge"),
        ("server.assistant.app.answer_judge", "answer-judge"),
    ],
)
async def test_each_judged_item_is_a_background_root_over_its_generation(
    monkeypatch: pytest.MonkeyPatch, module: str, name: str
) -> None:
    import importlib

    judge = importlib.import_module(module)
    monkeypatch.setattr(judge, "_judge_one", _generation)
    if hasattr(judge, "_judged"):  # the judge's own count of what it judged
        monkeypatch.setattr(judge, "_judged", judge._judged)
    with capture(monkeypatch) as cap:
        await _drain(judge._q, {"item": 1})
        await _drain(judge._q, {"item": 2})
    background = cap.unit_roots("background")
    assert [s.name for s in background] == [f"background.{name}"] * 2
    generations = [s for s in cap.spans() if s.name.startswith("llm.")]
    assert [g.parent.span_id for g in generations] == [s.context.span_id for s in background]
    assert cap.orphans() == []


async def test_a_score_post_exports_no_span(monkeypatch: pytest.MonkeyPatch) -> None:
    from server.observability import langfuse_scores

    async def post(_item: Any) -> None:
        trace.get_tracer("opentelemetry.instrumentation.httpx").start_span("POST").end()

    monkeypatch.setattr(langfuse_scores._q, "_handle", post)
    with capture(monkeypatch) as cap:
        await _drain(langfuse_scores._q, {"score": 1})
    assert cap.spans() == [] and roots.orphan_roots_last_hour() == 0


def test_every_queue_says_whether_its_items_are_traced() -> None:
    """A queue that inherited no choice would drop its items' spans or make them orphans."""
    missing = []
    for path in (ROOT / "server").rglob("*.py"):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if (
                isinstance(node, ast.Call)
                and getattr(node.func, "id", getattr(node.func, "attr", "")) == "LoopBoundQueue"
                and "traced" not in {k.arg for k in node.keywords}
            ):
                missing.append(f"{path.relative_to(ROOT)}:{node.lineno}")
    assert missing == []


async def test_background_work_is_a_root_of_its_own_inside_a_request(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with capture(monkeypatch) as cap:
        with trace.get_tracer("loom.handlers").start_as_current_span(
            "request", attributes={roots.ROOT_ATTR: "http"}
        ):
            with roots.background("probe"):
                with otel.traced("inner"):
                    pass
    (unit,) = cap.unit_roots("background")
    (inner,) = cap.named("inner")
    assert unit.name == "background.probe" and unit.parent is None
    assert inner.parent.span_id == unit.context.span_id
    assert cap.orphans() == []


def test_a_sign_in_request_exports_no_span(monkeypatch: pytest.MonkeyPatch) -> None:
    def answer(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"access_token": "t"})

    app = FastAPI()
    upstream = httpx.AsyncClient(transport=httpx.MockTransport(answer))

    @app.get("/oauth/callback")
    async def callback() -> dict[str, str]:
        await upstream.post("https://idp.example.com/token")
        return {}

    @app.get("/v1/elsewhere")
    async def elsewhere() -> dict[str, str]:
        await upstream.post("https://idp.example.com/token")
        return {}

    app.add_middleware(otel.UntracedSignIn)
    excluded = otel._fastapi_excluded_urls()
    with capture(monkeypatch, app, excluded_urls=excluded) as cap:
        HTTPXClientInstrumentor.instrument_client(upstream, tracer_provider=cap.provider)
        with TestClient(app) as http:
            assert http.get("/oauth/callback?code=secret").status_code == 200
            assert cap.spans() == []
            assert http.get("/v1/elsewhere").status_code == 200
    assert {s.kind for s in cap.roots()} == {SpanKind.SERVER}
    assert cap.orphans() == []


# --- the census ------------------------------------------------------------------------


class _Counter:
    def __init__(self) -> None:
        self.added: list[tuple[int, dict[str, str]]] = []

    def add(self, n: int, attributes: dict[str, str]) -> None:
        self.added.append((n, attributes))


def test_a_stray_root_is_marked_counted_and_named_by_its_scope(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    counter = _Counter()
    with capture(monkeypatch) as cap:
        monkeypatch.setattr(roots, "_counter", counter)
        trace.get_tracer("loom.handlers").start_span("stray", context=context.Context()).end()
        trace.get_tracer("some.library").start_span("other", context=context.Context()).end()
    stray, other = cap.orphans()
    assert stray.attributes[roots.ORPHAN_ATTR] is True and other.name == "other"
    assert roots.orphan_roots_last_hour() == 2
    assert counter.added == [(1, {"scope": "loom.handlers"}), (1, {"scope": "other"})]


def test_a_remote_parent_makes_a_root_and_the_envelope_is_registered(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    remote = SpanContext(0x1, 0x2, is_remote=True, trace_flags=_SAMPLED)
    under_remote = trace.set_span_in_context(NonRecordingSpan(remote))
    with capture(monkeypatch) as cap:
        trace.get_tracer("loom.handlers").start_span("continued", context=under_remote).end()
        envelope = trace.get_tracer(roots.ENVELOPE_SCOPE)
        envelope.start_span("POST /v1/op", context=under_remote, kind=SpanKind.SERVER).end()
    assert [s.name for s in cap.orphans()] == ["continued"]
    assert roots.orphan_roots_last_hour() == 1


def test_private_work_is_neither_exported_nor_counted(monkeypatch: pytest.MonkeyPatch) -> None:
    with capture(monkeypatch) as cap:
        with private_work():
            trace.get_tracer("loom.handlers").start_span("private").end()
            with roots.unit_root("background", "background.private") as unit:
                assert unit is None
    assert cap.spans() == [] and roots.orphan_roots_last_hour() == 0


def test_the_count_covers_the_last_hour(monkeypatch: pytest.MonkeyPatch) -> None:
    now = [10_000.0]
    monkeypatch.setattr(roots.time, "monotonic", lambda: now[0])
    with capture(monkeypatch):
        trace.get_tracer("loom.handlers").start_span("stray", context=context.Context()).end()
        now[0] += 59 * 60
        assert roots.orphan_roots_last_hour() == 1
        now[0] += 2 * 60
        assert roots.orphan_roots_last_hour() == 0


# --- the sampler -----------------------------------------------------------------------


def _sampled(sampler: Any, parent: Any = None) -> bool:
    result = sampler.should_sample(parent, 0xABC, "span")
    return bool(result.decision.is_sampled())


def test_the_sampler_keeps_the_deployments_choice_and_drops_untraced_work(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("OTEL_TRACES_SAMPLER", raising=False)
    monkeypatch.delenv("OTEL_TRACES_SAMPLER_ARG", raising=False)
    inner = roots.env_sampler()
    assert inner.get_description().startswith("ParentBased{root:AlwaysOnSampler")
    sampler = roots.LoomSampler(inner)
    assert _sampled(sampler)
    with roots.untraced():
        assert not _sampled(sampler)
    kept = SpanContext(0x1, 0x2, is_remote=True, trace_flags=_SAMPLED)
    dropped = SpanContext(0x1, 0x2, is_remote=True, trace_flags=TraceFlags(TraceFlags.DEFAULT))
    assert _sampled(sampler, trace.set_span_in_context(NonRecordingSpan(kept)))
    assert not _sampled(sampler, trace.set_span_in_context(NonRecordingSpan(dropped)))


def test_a_deployments_ratio_still_applies(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OTEL_TRACES_SAMPLER", "traceidratio")
    monkeypatch.setenv("OTEL_TRACES_SAMPLER_ARG", "0")
    sampler = roots.LoomSampler(roots.env_sampler())
    assert not _sampled(sampler)
    with roots.untraced():
        assert not _sampled(sampler)


# --- live legs -------------------------------------------------------------------------


async def test_each_live_leg_is_a_root_linked_to_its_caller(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.live.app import broker

    audit_rows(monkeypatch)
    engine = ScriptedEngine()
    legs = [leg(registration(name), engine) for name in ("a", "b")]
    with capture(monkeypatch) as cap:
        with trace.get_tracer("loom.handlers").start_as_current_span(
            "loom.http", attributes={roots.ROOT_ATTR: "http"}
        ) as caller:
            await broker.run(legs, time.monotonic() + 2, reach())
    leg_roots = cap.unit_roots("live_leg")
    assert [s.name for s in leg_roots] == ["live.leg", "live.leg"]
    assert {s.attributes["loom.live.kind"] for s in leg_roots} == {"search"}
    assert len({s.context.trace_id for s in leg_roots}) == 2
    for root in leg_roots:
        assert [link.context.span_id for link in root.links] == [caller.get_span_context().span_id]
    assert cap.orphans() == []

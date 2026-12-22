"""Each ledger row names the MCP listing its call came from, as a label for cost reports.

An MCP call is named by its connection's listing, which the URL decides, whatever a
header or `_meta.loom` declares. An HTTP request is named by the `x-loom-toolset` header
a plugin's hooks send, read as the listing reads a toolset; a value that names no
listing names nothing.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest
from opentelemetry import trace
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

from server.observability import invocation, ledger
from server.operations.toolsets import resolve_toolset
from server.settings import settings


@pytest.fixture
def spans(monkeypatch: pytest.MonkeyPatch):
    exporter = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    monkeypatch.setattr(trace, "get_tracer", provider.get_tracer)
    yield exporter
    provider.shutdown()


@pytest.fixture
def mcp_client(monkeypatch: pytest.MonkeyPatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from server.transport import mcp

    monkeypatch.setattr(settings, "identity_provider", "single-user")
    app = FastAPI()
    mcp.attach(app)
    with TestClient(app) as client:
        yield client


@pytest.mark.parametrize(
    ("header", "bound"),
    [
        ("coding+context", "coding+context"),
        ("coding context", "coding+context"),  # a URL's decoded `+`
        ("Context,Coding", "context+coding"),
        ("nope", ""),
        ("context+all", ""),
        ("coding+" * 40, ""),
    ],
)
def test_a_declared_header_names_a_listing_or_nothing(header: str, bound: str) -> None:
    with invocation.http_call({"x-loom-toolset": header}, "memory.get"):
        assert invocation.declared("toolset") == bound
    assert invocation.declared("toolset") == ""


def test_the_connection_names_an_mcp_call_over_a_header_and_meta() -> None:
    params = {"_meta": {"loom": {"toolset": "tracker"}}}
    headers = {"x-loom-toolset": "core"}
    with invocation.mcp_call(params, headers, "tools/call", toolset="coding+context"):
        assert invocation.declared("toolset") == "coding+context"
    # With no connection to name it, `_meta.loom` wins over the header, as for every key.
    with invocation.mcp_call(params, headers, "tools/call"):
        assert invocation.declared("toolset") == "tracker"


@pytest.mark.parametrize(
    ("query", "named"),
    [
        ("?toolset=coding%2Bcontext", "coding+context"),
        ("?toolset=coding+context", "coding+context"),
    ],
)
def test_an_mcp_call_span_names_the_url_s_listing(
    spans: InMemorySpanExporter, mcp_client: Any, query: str, named: str
) -> None:
    response = mcp_client.post(
        f"/mcp{query}",
        headers={"x-loom-toolset": "core"},
        json={
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {
                "name": "loom_op",
                "arguments": {"op": "help"},
                "_meta": {"loom": {"toolset": "tracker"}},
            },
        },
    )
    assert not response.json()["result"]["isError"]
    (root,) = [s for s in spans.get_finished_spans() if s.attributes.get("loom.call.root")]
    assert root.attributes["loom.call.toolset"] == named


def test_an_mcp_call_with_no_toolset_names_the_deployment_s(
    spans: InMemorySpanExporter, mcp_client: Any
) -> None:
    mcp_client.post(
        "/mcp",
        headers={"x-loom-toolset": "coding+context"},
        json={
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": "loom_op", "arguments": {"op": "help"}},
        },
    )
    (root,) = [s for s in spans.get_finished_spans() if s.attributes.get("loom.call.root")]
    assert root.attributes["loom.call.toolset"] == resolve_toolset(None, settings.mcp_toolset)


def test_the_ledger_row_carries_the_declared_toolset(monkeypatch: pytest.MonkeyPatch) -> None:
    from server.observability import events

    captured: list[Any] = []
    monkeypatch.setattr(events, "get_emitter", lambda: SimpleNamespace(emit=captured.append))
    monkeypatch.setattr(ledger, "get_emitter", lambda: SimpleNamespace(emit=captured.append))
    common: dict[str, Any] = {
        "identity": {
            "org": "acme",
            "namespace": "app",
            "agent": "claude-code",
            "user_id": "-",
            "session_id": "-",
        },
        "request_id": "r",
        "latency_ms": 3,
        "success": True,
        "error_code": "",
    }
    with invocation.http_call({"x-loom-toolset": "coding context"}, "memory.get"):
        ledger.emit_agent_event(op_name="memory.get", raw_args={"memory_key": "k"}, **common)
        # A payload-free op's row keeps its label too.
        ledger.emit_agent_event(op_name="live.query", raw_args={"calls": []}, **common)
    with invocation.mcp_call({}, {}, "tools/call", toolset="coding+context"):
        ledger.emit_agent_event(op_name="knowledge.get", raw_args={"source_uri": "a"}, **common)
    ledger.emit_agent_event(op_name="memory.get", raw_args={"memory_key": "k"}, **common)
    assert [row.args.get("toolset") for row in captured] == [
        "coding+context",
        "coding+context",
        "coding+context",
        None,
    ]

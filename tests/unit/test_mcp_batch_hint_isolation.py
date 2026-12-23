"""A batched MCP entry's ledger row carries only its own mentor hint, traffic
class, run and consumer.

A JSON-RPC batch runs its entries sequentially in one task, and each of these
lives in a ContextVar the ledger row reads (`out_hint_code`, `traffic_class`,
`run_id`, `consumer`). Left set by a call that succeeded, they would put the
previous entry's values on the next entry's row — a refusal that showed no hint
and never reached the classifier.
"""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

from server.observability import consumer, ledger, run_context, traffic_class
from server.transport import mcp, mcp_call, mcp_outcome, mcp_primer


def test_a_refused_entry_does_not_record_the_previous_entrys_hint_or_class(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen: list[tuple[str, str]] = []

    def _emit(op_name: str, *a: Any, **k: Any) -> None:
        seen.append(
            (
                k.get("error_code", ""),
                ledger.current_hint_code(),
                traffic_class.current_traffic_class(),
            )
        )

    async def _no_defaults(auth: Any, client_name: str | None = None) -> None:
        return None

    monkeypatch.setattr(mcp_call, "_emit_mcp_event", _emit)

    monkeypatch.setattr(mcp_outcome, "_emit_mcp_event", _emit)
    monkeypatch.setattr(mcp_call, "_caller_defaults", _no_defaults)

    async def batch() -> None:
        # What a previous entry's success left behind.
        ledger.set_hint_context("unused_plane")
        traffic_class.set_current_traffic_class("bench", "claim")
        params = {"name": "loom_memory_get", "arguments": {"memory_key": 5}}
        await mcp_call._call_tool(2, params)

    asyncio.run(batch())
    assert seen == [("VALIDATION_FAILED", "", "")]


def test_an_initialize_after_a_served_call_records_none_of_its_state(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """MCP forbids `initialize` in a batch, but a client that sends one after a call
    gets an `mcp.initialize` row of the handshake's own: not the call's hint, traffic
    class, run or consumer."""
    rows: list[Any] = []

    class _Emitter:
        def emit(self, ev: Any) -> None:
            rows.append(ev)

    async def _instructions(*_a: Any, **_k: Any) -> str:
        return "primer"

    async def _defaults(auth: Any, client_name: str | None = None) -> dict[str, str]:
        return {"org": "o", "namespace": "ns", "agent": "a"}

    monkeypatch.setattr(ledger, "get_emitter", lambda: _Emitter())
    monkeypatch.setattr(mcp, "_initialize_instructions", _instructions)
    monkeypatch.setattr(mcp_primer, "_caller_defaults", _defaults)

    async def dispatch(req: dict[str, Any]) -> dict[str, Any] | None:
        if req["method"] == "tools/call":
            # What a served `loom_memory_get` of a missing key leaves on the task.
            ledger.set_hint_context("get_miss")
            traffic_class.set_current_traffic_class("bench", "claim")
            run_context.set_ledger_run("run-1")
            consumer.set_current_consumer("harness", "self-reported")
            return {"jsonrpc": "2.0", "id": req["id"], "result": {}}
        return await mcp._dispatch_request(req, auth=object(), client_name="client")

    get = {"name": "loom_memory_get", "arguments": {"memory_key": "missing"}}
    batch = [
        {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": get},
        {"jsonrpc": "2.0", "id": 2, "method": "initialize", "params": {}},
    ]
    asyncio.run(mcp._dispatch_batch(batch, dispatch))
    (row,) = rows
    assert (
        row.operation,
        row.args.get("out_hint_code"),
        row.traffic_class,
        row.run_id,
        row.consumer,
    ) == ("mcp.initialize", None, "", "", "anonymous")

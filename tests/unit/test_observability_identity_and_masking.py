"""Identity, erasability and masking.

Each of these pins a defect that would be silent: a dead join column, a
transport session that never reaches telemetry, two spellings of "anonymous", and
two backends that disagree about whether user content may leave the process.
"""

from __future__ import annotations

from typing import Any

import pytest


def test_anonymous_actor_has_exactly_one_spelling() -> None:
    """HTTP and MCP both say "anonymous".

    A second spelling would split unauthenticated traffic across two identities
    in every by-user view, and the split would encode the transport — which the
    `loom.transport` label already carries.
    """
    import ast
    from pathlib import Path

    from server.transport._common import ANONYMOUS_ACTOR

    assert ANONYMOUS_ACTOR == "anonymous"
    # AST, not a text search: a comment may name the other spelling, and a text search cannot tell a value from prose.
    root = Path(__file__).resolve().parents[2] / "server"
    offenders: list[str] = []
    for p in root.rglob("*.py"):
        for node in ast.walk(ast.parse(p.read_text())):
            if isinstance(node, ast.Constant) and node.value == "mcp-anonymous":
                offenders.append(f"{p.relative_to(root).as_posix()}:{node.lineno}")
    assert not offenders, f"the second spelling is back in: {offenders}"


def test_agent_events_carries_the_trace_id(monkeypatch: pytest.MonkeyPatch) -> None:
    """`agent_events.trace_id` is set.

    It is the join key between loom's own cost/latency rows and the trace in
    ClickStack and Langfuse — the same 32-char hex Langfuse uses as its `traceId`.
    A row carrying '' cannot be joined.
    """
    from server.observability import ledger

    captured: list[Any] = []

    class _Emitter:
        def emit(self, ev: Any) -> None:
            captured.append(ev)

    monkeypatch.setattr(ledger, "get_emitter", lambda: _Emitter())

    class _Ctx:
        trace_id = 0x0123456789ABCDEF0123456789ABCDEF
        is_valid = True

    class _Span:
        def get_span_context(self) -> Any:
            return _Ctx()

    import opentelemetry.trace as _t

    monkeypatch.setattr(_t, "get_current_span", lambda: _Span())

    ledger.emit_agent_event(
        op_name="memory.search",
        identity={
            "org": "o",
            "namespace": "n",
            "agent": "a",
            "user_id": "u",
            "session_id": "s",
        },
        request_id="r",
        latency_ms=5,
        success=True,
        error_code="",
    )
    assert captured, "no event emitted"
    assert captured[0].trace_id == "0123456789abcdef0123456789abcdef"


def test_missing_trace_context_still_emits_the_event(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Telemetry enrichment must never cost us the billing row.

    `agent_events` feeds cost reporting; dropping an event because no span was
    active would lose real money data to an observability nicety.
    """
    from server.observability import ledger

    captured: list[Any] = []

    class _Emitter:
        def emit(self, ev: Any) -> None:
            captured.append(ev)

    monkeypatch.setattr(ledger, "get_emitter", lambda: _Emitter())

    import opentelemetry.trace as _t

    def _boom() -> Any:
        raise RuntimeError("no otel")

    monkeypatch.setattr(_t, "get_current_span", _boom)
    ledger.emit_agent_event(
        op_name="memory.get",
        identity={
            "org": "o",
            "namespace": "n",
            "agent": "a",
            "user_id": "u",
            "session_id": "s",
        },
        request_id="r",
        latency_ms=1,
        success=True,
        error_code="",
    )
    assert captured and captured[0].trace_id == ""


def test_mcp_session_id_is_the_fallback_session() -> None:
    """MCP traces carry a session even when the payload names none.

    `Mcp-Session-Id` (generated and cached to resolve the client name) reaches
    the observability layer, so an agent's whole conversation over MCP is
    navigable. The payload `session_id` still wins:
    that is the CONVERSATION, a loom concept that scopes memory, and is what an
    operator means. The transport session is the fallback.
    """
    from server.transport.mcp_outcome import _span_identity

    class _Op:
        name = "memory.search"

    class _In:
        org = "o"
        namespace = "n"
        agent = "a"
        user_id = "u"
        session_id = "-"  # the unset sentinel

    ident = _span_identity(_Op(), _In(), None, "req-1", "mcp-sess-abc", {})
    assert ident["session_id"] == "mcp-sess-abc"

    class _InWithSession(_In):
        session_id = "real-conversation"

    ident2 = _span_identity(_Op(), _InWithSession(), None, "req-2", "mcp-sess-abc", {})
    assert ident2["session_id"] == "real-conversation", (
        "the payload session is the conversation and must win over the transport connection id"
    )


def test_sentinel_session_never_becomes_a_literal_session(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """ "-" is loom's unset marker, not a session named "-"."""
    from server.transport.mcp_outcome import _span_identity

    class _Op:
        name = "memory.get"

    class _In:
        org = "o"
        namespace = "n"
        agent = "a"
        user_id = "u"
        session_id = "-"

    assert _span_identity(_Op(), _In(), None, "r", "", {})["session_id"] is None


def test_mcp_sets_span_identity_before_running_the_handler() -> None:
    """Provider spans are created INSIDE the handler.

    MCP sets the identity through `set_loom_attributes`, so calling it after
    `await gates.handled(...)`, which runs the handler, would leave every `llm.*` and
    `embed.*` span of an MCP request with no loom.org/namespace/operation and no Langfuse
    session or user, on the transport that matters most (Claude Desktop, Cursor, Claude
    Code).

    Worse in a JSON-RPC batch: the ContextVar is task-scoped, so entry N's provider
    spans would be stamped with entry N-1's tenant — one tenant's LLM spend
    attributed to another.

    Asserted structurally because there is no unit-level seam here: the ordering
    is the whole contract, and a refactor that moves the call down would silently
    break it.
    """
    import ast
    from pathlib import Path

    src = (Path(__file__).resolve().parents[2] / "server" / "transport" / "mcp_call.py").read_text()
    defs = {
        node.name: node
        for node in ast.parse(src).body
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef)
    }

    def calls(function: str) -> list[str]:
        """What `function` calls, in source order."""
        found = [
            (node.lineno, node.col_offset, ast.unparse(node.func))
            for node in ast.walk(defs[function])
            if isinstance(node, ast.Call)
        ]
        return [name for *_, name in sorted(found)]

    # A replay's span needs the tenant's tags for erasure; the handler runs after both.
    steps = ("_stamp_call_span", "_idempotency_gate", "_handled_within_budget")
    assert [name for name in calls("_call_tool") if name in steps] == list(steps), (
        "_call_tool must stamp the span before the idempotency gate and the handler: a "
        "replay's span needs the tenant's tags, and the handler's provider spans too"
    )
    assert "gates.handled" in calls("_handled_within_budget")


def test_the_mcp_call_span_names_the_tenant_the_gate_admitted(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The call span and the identity capture consent reads carry the tenant the gate
    admitted (`rl_org`, `rl_ns`), not the input's own org and namespace: a code or tracker
    op that names no namespace runs on its plane's default, which only the gate's tenant
    names."""
    from types import SimpleNamespace

    from server.transport import mcp_call

    stamped: list[dict[str, Any]] = []

    def capture(**attributes: Any) -> None:
        stamped.append(attributes)

    monkeypatch.setattr(mcp_call.otel, "set_loom_attributes", capture)
    input_obj = SimpleNamespace(
        org="input-org", namespace="input-ns", agent="a", user_id="u", session_id="s"
    )
    call = SimpleNamespace(
        op=SimpleNamespace(name="memory.get"),
        auth=None,
        request_id="r",
        mcp_session_id="",
        arguments={},
        rl_org="gate-org",
        rl_ns="gate-ns",
    )
    identity = mcp_call._stamp_call_span(call, input_obj)  # type: ignore[arg-type]
    assert identity is not None
    (attributes,) = stamped
    assert (attributes["org"], attributes["namespace"]) == ("gate-org", "gate-ns")
    assert (identity["org"], identity["namespace"]) == ("gate-org", "gate-ns")

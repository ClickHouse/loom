"""One root span per Loom call, with the caller metadata and outcome of that call.

Each HTTP op and each MCP `tools/call` starts its own trace, because Langfuse
erasure deletes whole traces and an MCP batch can mix namespaces. The span the
call runs under (the request span, or the batch entry span in a batch) gets the
same identity, so ClickStack's per-span erasure finds it.
"""

from __future__ import annotations

import asyncio
import contextlib
import contextvars
import re
from collections.abc import Iterator, Mapping
from typing import Any

from server.core.diagnostics import codes_only
from server.core.errors import TIMEOUT_CODES, LoomServerError, error_class

_ID = re.compile(r"[a-zA-Z0-9_.:-]{1,128}")
_current: contextvars.ContextVar[dict[str, str] | None] = contextvars.ContextVar(
    "loom_invocation", default=None
)
_enclosing: contextvars.ContextVar[Any] = contextvars.ContextVar(
    "loom_invocation_enclosing", default=None
)
_active: contextvars.ContextVar[Any] = contextvars.ContextVar(
    "loom_invocation_active", default=None
)
_ATTRIBUTES = {
    "origin": "loom.call.origin",
    "transport": "loom.call.transport",
    "caller_type": "loom.call.caller_type",
    "hook_event": "loom.call.hook_event",
    "hook_name": "loom.call.hook_name",
    "conversation_id": "loom.prompt.conversation_id",
    "prompt_id": "loom.prompt.prompt_id",
    "tool_call_id": "loom.prompt.tool_call_id",
    "benchmark_run_id": "loom.benchmark.run_id",
    "benchmark_case_id": "loom.benchmark.case_id",
    "benchmark_variant": "loom.benchmark.variant",
}
_DECLARED = tuple(key for key in _ATTRIBUTES if key not in ("origin", "transport", "caller_type"))
# A caller cannot claim to be a worker: the server binds that origin itself.
_ORIGINS = {"tool", "hook", "unknown"}
_CALLERS = {"plugin", "sdk", "cli", "agent"}
# Requests Loom declined; a deployment that cannot serve (`configuration`) is an error.
_REFUSALS = {"input", "auth", "capacity"}
_TOOL_OBSERVATION = {"langfuse.observation.type": "tool"}


def _identifier(value: Any) -> str:
    return value if isinstance(value, str) and _ID.fullmatch(value) else ""


def parse(value: Any) -> dict[str, str]:
    """The caller metadata a request may declare, dropping anything malformed."""
    source = value if isinstance(value, dict) else {}
    parsed = {key: _identifier(source.get(key)) for key in _DECLARED}
    caller = source.get("caller_type")
    if isinstance(caller, str) and caller in _CALLERS:
        parsed["caller_type"] = caller
    origin = source.get("origin")
    parsed["origin"] = origin if isinstance(origin, str) and origin in _ORIGINS else "unknown"
    return {key: item for key, item in parsed.items() if item}


def _header_values(headers: Mapping[str, str]) -> dict[str, Any]:
    values: dict[str, Any] = {
        key: headers.get("x-loom-" + key.replace("_", "-")) for key in _DECLARED
    }
    values["caller_type"] = headers.get("x-loom-caller-type")
    values["origin"] = headers.get("x-loom-call-origin")
    return values


def from_headers(headers: Mapping[str, str]) -> dict[str, str]:
    return parse(_header_values(headers))


@contextlib.contextmanager
def bind(values: Mapping[str, str]) -> Iterator[None]:
    token = _current.set(dict(values))
    try:
        yield
    finally:
        _current.reset(token)


def stamp(span: Any) -> None:
    for key, value in (_current.get() or {}).items():
        span.set_attribute(_ATTRIBUTES[key], value)
        span.set_attribute("langfuse.trace.metadata.loom_" + key, value)


def enclosing_span() -> Any:
    """The span the current call runs under (the request span, or the batch
    entry span in a batch), or None."""
    return _enclosing.get()


def mark_batch_request(auth: Any) -> None:
    """Mark the current span as an MCP batch's request span: Langfuse drops it,
    and it carries the token's org and subject. Its calls may name different
    namespaces, so it names none."""
    try:
        from opentelemetry import trace

        span = trace.get_current_span()
        if not span.is_recording():
            return
        span.set_attribute("loom.call.enclosing", True)
        if auth is not None:
            span.set_attribute("loom.org", auth.org)
            span.set_attribute("loom.user_id", auth.subject)
            span.set_attribute("enduser.id", auth.subject)
    except Exception:  # noqa: BLE001 — request span metadata must not fail a batch
        pass


def stamp_token_identity(auth: Any, operation: str, request_id: str = "") -> None:
    """Make an early refusal findable by the token's org and subject; the
    requested namespace is not trusted yet."""
    if auth is None:
        return
    from server.observability.otel import set_loom_attributes

    set_loom_attributes(
        op_name=operation,
        org=auth.org,
        namespace="-",
        agent="-",
        user_id=auth.subject,
        request_id=request_id,
        capture_level="off",
    )


def classify(code: Any, status: Any, category: Any = None) -> str:
    """The outcome of a failed call, the same on every transport. A failure
    that names no code, category or status counts as an error."""
    status = status if isinstance(status, int) and status else 500
    if code in TIMEOUT_CODES or status in (408, 504):
        return "timeout"
    if category is None:
        category, _ = error_class(code if isinstance(code, str) else "", status)
    return "refusal" if category in _REFUSALS else "error"


def record_outcome(span: Any, value: str) -> None:
    if span is None:
        return
    try:
        from opentelemetry.trace import StatusCode

        span.set_attribute("loom.call.outcome", value)
        span.set_attribute("langfuse.observation.metadata.loom_outcome", value)
        # A refusal is a request Loom declined, not a failure to serve it.
        if value in ("error", "timeout"):
            span.set_status(StatusCode.ERROR)
    except Exception:  # noqa: BLE001 — outcome telemetry must not fail a call
        pass


@contextlib.contextmanager
def mcp_call(
    params: Mapping[str, Any], headers: Mapping[str, str], operation: str
) -> Iterator[Any]:
    meta = params.get("_meta")
    meta = meta if isinstance(meta, dict) else {}
    values = _header_values(headers)
    supplied = meta.get("loom")
    if isinstance(supplied, dict):
        values.update(supplied)
    with bind({**parse(values), "transport": "mcp"}):
        carrier = _trace_context(headers, meta)
        with _call_span("mcp.tool", carrier, operation, _TOOL_OBSERVATION) as span:
            yield span


@contextlib.contextmanager
def http_call(headers: Mapping[str, str], operation: str) -> Iterator[Any]:
    with bind({**from_headers(headers), "transport": "http"}):
        with _call_span("loom.http", _trace_context(headers), operation) as span:
            yield span


def _error_outcome(error: BaseException) -> str:
    if isinstance(error, TimeoutError):
        return "timeout"
    detail = (
        error.to_detail() if isinstance(error, LoomServerError) else getattr(error, "detail", None)
    )
    detail = detail if isinstance(detail, dict) else {}
    return classify(detail.get("code"), getattr(error, "status_code", None), detail.get("category"))


@contextlib.contextmanager
def _call_span(
    name: str,
    carrier: Mapping[str, str],
    operation: str,
    attributes: Mapping[str, str] | None = None,
) -> Iterator[Any]:
    from server.observability import genai

    with genai.cleared_identity():
        if codes_only():
            yield None
            return
        span, outer = _start(name, carrier, attributes or {})
        enclosing, active = _enclosing.set(outer), _active.set(span)
        try:
            with _as_current(span):
                try:
                    if span is not None:
                        stamp(span)
                except Exception:  # noqa: BLE001 — caller metadata must not fail a call
                    pass
                name_call(operation)
                try:
                    yield span
                except BaseException as error:
                    # A client that hung up has no outcome to count.
                    if not isinstance(error, asyncio.CancelledError):
                        record_outcome(span, _error_outcome(error))
                    raise
        finally:
            _active.reset(active)
            _enclosing.reset(enclosing)


def name_call(operation: str) -> None:
    """Name the current call's span after the operation it resolved to."""
    span = _active.get()
    if span is None:
        return
    try:
        span.set_attribute("loom.operation", operation)
        span.set_attribute("langfuse.trace.name", operation)
    except Exception:  # noqa: BLE001 — span metadata must not fail a call
        pass


def _trace_context(*sources: Mapping[str, Any]) -> dict[str, str]:
    """The W3C trace context a call links to, both keys from the last source
    that has a `traceparent`."""
    for source in reversed(sources):
        parent = source.get("traceparent")
        if isinstance(parent, str) and len(parent) <= 512:
            state = source.get("tracestate")
            if isinstance(state, str) and len(state) <= 512:
                return {"traceparent": parent, "tracestate": state}
            return {"traceparent": parent}
    return {}


def _start(name: str, carrier: Mapping[str, str], attributes: Mapping[str, str]) -> tuple[Any, Any]:
    """Start a new root span linked to the caller's span and the span the call
    runs under. Returns the span and the span it runs under; both None when
    tracing is unavailable."""
    try:
        from opentelemetry import context, trace
        from opentelemetry.trace.propagation.tracecontext import TraceContextTextMapPropagator

        remote = TraceContextTextMapPropagator().extract(carrier)
        upstream = trace.get_current_span(remote).get_span_context()
        outer = trace.get_current_span()
        span_attributes: dict[str, str | bool] = {"loom.call.root": True, **attributes}
        if upstream.is_valid:
            span_attributes["langfuse.trace.metadata.loom_parent_trace_id"] = (
                f"{upstream.trace_id:032x}"
            )
        span = trace.get_tracer("loom.handlers").start_span(
            name,
            context=context.Context(),
            links=[trace.Link(c) for c in (upstream, outer.get_span_context()) if c.is_valid],
            attributes=span_attributes,
        )
    except Exception:  # noqa: BLE001 — optional tracing must not fail a call
        return None, None
    if not outer.is_recording():
        return span, None
    # Langfuse drops the span the call runs under: the call's trace replaces it.
    outer.set_attribute("loom.call.enclosing", True)
    return span, outer


@contextlib.contextmanager
def _as_current(span: Any) -> Iterator[None]:
    """Make `span` the current span for the block, then end it; a tracing
    failure never reaches the call."""
    if span is None:
        yield
        return
    try:
        from opentelemetry import context, trace

        token = context.attach(trace.set_span_in_context(span))
    except Exception:  # noqa: BLE001 — optional tracing must not fail a call
        token = None
    try:
        yield
    finally:
        try:
            if token is not None:
                context.detach(token)
            span.end()
        except Exception:  # noqa: BLE001 — closing telemetry must not fail a call
            pass

"""MCP transport — the stateless revision (2026-07-28) beside the session-based ones.

A request's era is read from that request alone: a request that names its revision in
`_meta`, or whose `MCP-Protocol-Version` header names a stateless revision, is a
stateless one. It opens no session and carries its client, capabilities, run and trace
context itself, and its standard headers repeat what its body says. Everything after
these checks is the dispatch both eras share, so a listing and a tool result are the
same on either. Leaf: it never imports `server.transport.mcp`.
"""

from __future__ import annotations

import base64
import binascii
import logging
from collections.abc import Mapping
from typing import Any

from server.core import mcp_revisions
from server.core.mcp_revisions import MODERN_PROTOCOL_VERSIONS
from server.observability.run_context import clean_run_id
from server.transport.mcp_config import (
    HEADER_MISMATCH,
    HEADERLESS_VERSION,
    INVALID_PARAMS,
    INVALID_REQUEST,
    META_CLIENT_CAPABILITIES,
    META_SERVER_INFO,
    METHOD_NOT_FOUND,
    SERVER_INFO,
    UNSUPPORTED_PROTOCOL_VERSION,
    _err,
    negotiate_protocol_version,
    requested_meta_version,
)

log = logging.getLogger(__name__)

# The session methods the stateless revision removed that the session-based revisions
# serve: a request of one is answered 404 with METHOD_NOT_FOUND there, as any method the
# endpoint does not serve is. A notification of one, `notifications/initialized` as
# clients send it, is accepted and ignored, as every notification is.
LEGACY_ONLY_METHODS = frozenset({"initialize", "notifications/initialized", "ping"})
# The methods whose `Mcp-Name` header repeats a body field, and the field.
_NAMED_BY = {"tools/call": "name", "prompts/get": "name", "resources/read": "uri"}
# Every method the endpoint serves, on either revision: the closed set a refusal's log line
# may name, so it carries no other text a caller sent. The endpoint answers
# `subscriptions/listen` itself and the rest in `mcp._dispatch_request`: a method added
# there is added here.
_SERVED_METHODS = frozenset(
    {
        *_NAMED_BY,
        *LEGACY_ONLY_METHODS,
        "server/discover",
        "subscriptions/listen",
        "notifications/cancelled",
        "tools/list",
        "prompts/list",
        "resources/list",
        "resources/templates/list",
        "skills/list",
        "skills/get",
    }
)
# A header value that holds a Base64-encoded string.
_BASE64_OPEN, _BASE64_CLOSE = "=?base64?", "?="
# The HTTP status of each error a stateless answer can carry; any other answers 200.
_ERROR_STATUS = {
    HEADER_MISMATCH: 400,
    UNSUPPORTED_PROTOCOL_VERSION: 400,
    INVALID_PARAMS: 400,
    INVALID_REQUEST: 400,
    METHOD_NOT_FOUND: 404,
}


def is_modern(payload: Any, protocol_header: str | None) -> bool:
    """Whether a single request speaks the stateless revision: its `_meta` names a
    revision, or its header names a stateless one, so a request that leaves `_meta` out
    is refused as that revision refuses it rather than served as a session request."""
    if not isinstance(payload, dict):
        return False
    return requested_meta_version(payload) is not None or (
        _stripped(protocol_header) in MODERN_PROTOCOL_VERSIONS
    )


def meta_refusal(payload: dict[str, Any]) -> dict[str, Any] | None:
    """INVALID_PARAMS for a stateless request whose `_meta` does not name its revision
    and its client capabilities; None for one that does."""
    params = payload.get("params")
    meta = params.get("_meta") if isinstance(params, dict) else None
    capabilities = meta.get(META_CLIENT_CAPABILITIES) if isinstance(meta, dict) else None
    if requested_meta_version(payload) is not None and isinstance(capabilities, dict):
        return None
    message = "Invalid params: _meta names no protocolVersion and clientCapabilities"
    return _err(payload.get("id"), INVALID_PARAMS, message)


def header_refusal(payload: dict[str, Any], headers: Mapping[str, str]) -> dict[str, Any] | None:
    """HEADER_MISMATCH when a standard header is missing, malformed or differs from the
    body: `MCP-Protocol-Version` from the `_meta` revision, `Mcp-Method` from the method,
    and for a named call `Mcp-Name` from its name or URI. Values are compared exactly,
    after the optional whitespace around a field value; a value outside visible ASCII is
    malformed. None when all agree."""
    method = payload.get("method")
    params = payload.get("params")
    expected = {
        "MCP-Protocol-Version": requested_meta_version(payload),
        "Mcp-Method": method if isinstance(method, str) else None,
    }
    field = _NAMED_BY.get(method) if isinstance(method, str) else None
    named = params.get(field) if field and isinstance(params, dict) else None
    if isinstance(named, str):
        expected["Mcp-Name"] = named
    for header, body_value in expected.items():
        what = _mismatch(headers.get(header), body_value, decode=header == "Mcp-Name")
        if what:
            # The header's name only: a value is the caller's text.
            log.info("mcp: refused a %s request: %s %s", _method_word(method), header, what)
            return _err(payload.get("id"), HEADER_MISMATCH, f"Header mismatch: {header} {what}")
    return None


def _mismatch(raw: str | None, body_value: str | None, *, decode: bool) -> str:
    """What is wrong with a header against the body's value, '' when nothing is."""
    if raw is None:
        return "is missing"
    value = _stripped(raw) or ""
    if not all(" " <= c <= "~" for c in value):
        return "holds a character outside visible ASCII"
    if decode and value.startswith(_BASE64_OPEN) and value.endswith(_BASE64_CLOSE):
        encoded = value[len(_BASE64_OPEN) : -len(_BASE64_CLOSE)]
        try:
            value = base64.b64decode(encoded, validate=True).decode("utf-8")
        except (binascii.Error, ValueError):
            return "is not valid Base64"
    return "" if value == body_value else "does not match the request body"


def _stripped(raw: str | None) -> str | None:
    """A field value without the optional whitespace around it (RFC 9110 §5.5)."""
    return raw.strip(" \t") if isinstance(raw, str) else None


def _method_word(method: Any) -> str:
    """A method the log may name: one the endpoint serves, else `stateless` (an unknown
    name, a list or an object too)."""
    return method if isinstance(method, str) and method in _SERVED_METHODS else "stateless"


def modern_result(result: dict[str, Any]) -> dict[str, Any]:
    """A stateless answer's result: complete, and naming the server in its `_meta`."""
    meta = result.get("_meta")
    own = meta if isinstance(meta, dict) else {}
    return {"resultType": "complete", **result, "_meta": {META_SERVER_INFO: SERVER_INFO, **own}}


def modern_answer(answer: dict[str, Any]) -> tuple[dict[str, Any], int]:
    """A stateless answer and its HTTP status: a result wrapped by `modern_result` at
    200, an error as it is at the status its code takes."""
    result = answer.get("result")
    if isinstance(result, dict):
        return {**answer, "result": modern_result(result)}, 200
    error = answer.get("error")
    code = error.get("code") if isinstance(error, dict) else None
    return answer, _ERROR_STATUS.get(code, 200) if isinstance(code, int) else 200


def declared_run(params: Any, headers: Mapping[str, str]) -> str:
    """The run a stateless request declares: `_meta.loom.run_id`, else its
    `X-Loom-Run-Id` header; '' for none."""
    meta = params.get("_meta") if isinstance(params, dict) else None
    loom = meta.get("loom") if isinstance(meta, dict) else None
    run = loom.get("run_id") if isinstance(loom, dict) else None
    named = clean_run_id(run) if isinstance(run, str) else ""
    return named or clean_run_id(headers.get("X-Loom-Run-Id"))


def request_revision(payload: Any, protocol_header: str | None, *, modern: bool) -> str:
    """The revision a POST speaks, as its ledger rows and the request count name it: a
    stateless request's `_meta` revision; a session request's header, an `initialize`'s
    negotiated revision, else the revision a request with no header speaks. One this
    build speaks, else `other`, so the label set stays closed."""
    header = _stripped(protocol_header)
    if modern:
        version = requested_meta_version(payload) or header
    elif header is not None:
        version = header
    elif isinstance(payload, dict) and payload.get("method") == "initialize":
        params = payload.get("params")
        asked = params.get("protocolVersion") if isinstance(params, dict) else None
        version = negotiate_protocol_version(asked)
    else:
        version = HEADERLESS_VERSION
    return version if version in mcp_revisions.BUILT_PROTOCOL_VERSIONS else "other"

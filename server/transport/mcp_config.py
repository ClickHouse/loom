"""MCP transport — constants and JSON-RPC envelope helpers.

Pure constants + tiny envelope helpers, no imports back into
``server.transport.mcp``. The dispatch loop and helper modules import from
here.
"""

from __future__ import annotations

import logging
from typing import Any

from server import __version__
from server.core import mcp_revisions
from server.core.listed_names import shown_name
from server.core.mcp_revisions import MODERN_PROTOCOL_VERSIONS

log = logging.getLogger(__name__)

SERVER_INFO = {"name": "loom", "version": __version__}

# `_meta` keys the 2026-07-28 revision defines. A request that names its revision in
# `_meta` is a stateless one, and carries its client and capabilities there too.
META_PROTOCOL_VERSION = "io.modelcontextprotocol/protocolVersion"
META_SERVER_INFO = "io.modelcontextprotocol/serverInfo"
META_CLIENT_INFO = "io.modelcontextprotocol/clientInfo"
META_CLIENT_CAPABILITIES = "io.modelcontextprotocol/clientCapabilities"
META_SUBSCRIPTION_ID = "io.modelcontextprotocol/subscriptionId"

# The revision the coding-agent plugins and the SDK toolset helper speak: a served set
# without it refuses them (`warn_if_narrowed_past_clients`).
WIDELY_SPOKEN_VERSION = "2025-11-25"
# The revision a session-based request with no `MCP-Protocol-Version` header speaks
# (the 2025-06-18 transport rule), and every revision whose clients send no header.
HEADERLESS_VERSION = "2025-03-26"
HEADERLESS_VERSIONS = (HEADERLESS_VERSION, "2024-11-05")

# Cache hints the list results carry (2026-07-28 `CacheableResult`; harmless
# extra fields to earlier clients, whose result schemas pass unknown keys
# through). The listings vary by URL (`?toolset=`), never by caller, except on
# a `coding` connection whose URL asks for the compact profile, whose lists follow
# the request's repository header (`mcp_tools.lists_follow_code_scope`), and on a
# plugin connection, whose `tools/list` follows its `X-Loom-Tool-Loading` header
# (`mcp_tools.tools_follow_loading_header`): those are `private`.
LIST_TTL_MS = 300_000
PRIMER_TTL_MS = 60_000


def served_versions() -> tuple[str, ...]:
    """The revisions the endpoint serves, latest first: every built one when
    `mcp_protocol_versions` is empty, else the ones it names, in built order."""
    from server.settings import settings

    named = mcp_revisions.named_revisions(settings.mcp_protocol_versions)
    built = mcp_revisions.BUILT_PROTOCOL_VERSIONS
    return tuple(v for v in built if v in named) if named else built


def served_legacy_versions() -> tuple[str, ...]:
    """The served revisions that open a session with `initialize`."""
    return tuple(v for v in served_versions() if v not in MODERN_PROTOCOL_VERSIONS)


def negotiate_protocol_version(requested: Any) -> str | None:
    """The revision to answer an `initialize` with: the requested one when it is a served
    session-based revision, else the latest served one (lifecycle spec: "the server MUST
    respond with another protocol version it supports … SHOULD be the latest"). None
    when no session-based revision is served."""
    legacy = served_legacy_versions()
    if isinstance(requested, str) and requested in legacy:
        return requested
    return legacy[0] if legacy else None


def headerless_served() -> bool:
    """Whether a session request with no `MCP-Protocol-Version` header is served: it
    speaks a revision from before the header, and one of those is served."""
    served = served_versions()
    return any(v in served for v in HEADERLESS_VERSIONS)


def protocol_version_supported(version: Any, *, modern: bool) -> bool:
    """Whether a request of its era may name `version`: a served stateless revision for a
    stateless request, a served session-based one otherwise."""
    if not isinstance(version, str) or version not in served_versions():
        return False
    return (version in MODERN_PROTOCOL_VERSIONS) == modern


# The value `warn_if_narrowed_past_clients` read last when it left out
# `WIDELY_SPOKEN_VERSION`, else None: a live refresh warns once per changed value.
_last_narrowed: str | None = None


def _newly_narrowed(value: str | None) -> bool:
    """Record `value`, the setting when it narrows the served revisions past
    `WIDELY_SPOKEN_VERSION` and else None, and whether it is a narrowing that differs
    from the one recorded before."""
    global _last_narrowed
    last, _last_narrowed = _last_narrowed, value
    return value is not None and value != last


def warn_if_narrowed_past_clients() -> None:
    """Log one warning when the served revisions leave out `WIDELY_SPOKEN_VERSION`: at
    start, and once per changed value as the live settings refresh."""
    from server.settings import settings

    value = settings.mcp_protocol_versions
    narrowed = WIDELY_SPOKEN_VERSION not in served_versions()
    if not _newly_narrowed(value if narrowed else None):
        return
    log.warning(
        "mcp_protocol_versions=%r leaves out %s: the coding-agent plugins and the SDK "
        "toolset helper speak only that revision, so the MCP endpoint refuses them",
        value,
        WIDELY_SPOKEN_VERSION,
    )


def requested_meta_version(payload: Any) -> str | None:
    """The `_meta["io.modelcontextprotocol/protocolVersion"]` a request carries,
    or None when it carries none (every session-based client)."""
    if not isinstance(payload, dict):
        return None
    params = payload.get("params")
    meta = params.get("_meta") if isinstance(params, dict) else None
    v = meta.get(META_PROTOCOL_VERSION) if isinstance(meta, dict) else None
    return v if isinstance(v, str) else None


def unsupported_version_error(req_id: Any, requested: Any) -> dict[str, Any]:
    """`UnsupportedProtocolVersionError` (-32022): the error that tells a client which
    revisions to retry with, every served one. It repeats the revision asked for only when
    that can be listed (`shown_name`)."""
    data: dict[str, Any] = {"supported": list(served_versions())}
    if shown_name(requested) is not None:
        data["requested"] = requested
    return _err(req_id, UNSUPPORTED_PROTOCOL_VERSION, "Unsupported protocol version", data)


def cache_hints(ttl_ms: int, scope: str) -> dict[str, Any]:
    return {"ttlMs": int(ttl_ms), "cacheScope": scope}


# ============================================================
# MCP client provenance
# ============================================================
#
# Writes are attributed to the actual client (Cursor, Claude Code, and others), not a
# blanket default. The `initialize` handshake's `params.clientInfo.name` is
# the only self-identification the protocol gives us; we slugify it into an
# agent id. The transport is stateless, so we keep the name for the caller's
# session (the token's org, subject and pinned end user and the `Mcp-Session-Id`
# header together) to correlate `initialize` with later `tools/call` POSTs. A miss
# reads the agent a server-assigned id names, else the default agent.

_DEFAULT_MCP_AGENT = "claude-desktop"


# ============================================================
# JSON-RPC envelope helpers
# ============================================================


def _ok(req_id: Any, result: dict[str, Any]) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": req_id, "result": result}


def _err(req_id: Any, code: int, message: str, data: Any = None) -> dict[str, Any]:
    err: dict[str, Any] = {"code": code, "message": message}
    if data is not None:
        err["data"] = data
    return {"jsonrpc": "2.0", "id": req_id, "error": err}


# JSON-RPC reserved error codes
PARSE_ERROR = -32700
INVALID_REQUEST = -32600
METHOD_NOT_FOUND = -32601
INVALID_PARAMS = -32602
TOOL_EXEC_FAILED = -32000  # implementation-defined
SERVER_ERROR = -32000  # the same server-error code, for a method that runs no tool
# MCP-reserved (2026-07-28 error-code allocation): a standard header is missing or
# differs from the body, and the version the client asked for is not one this transport
# serves.
HEADER_MISMATCH = -32020
UNSUPPORTED_PROTOCOL_VERSION = -32022
# A resource that is not there, on the session-based revisions; 2026-07-28 answers
# INVALID_PARAMS.
RESOURCE_NOT_FOUND = -32002

# Entries one JSON-RPC batch may hold: only tools/call meets the rate limiter, and not
# loom_activate or loom_op's catalog, so the batch length bounds one request's work.
MAX_BATCH_ENTRIES = 64  # not a setting: a protocol bound, not a deployment's capacity

# Id of a transport-level error frame when the request carried none, or one no answer
# can return (`mcp_op.invalid_request_id`). MCP narrows `JSONRPCError.id` to
# string | number, so `null` is never an option. The id is the transport's own: the id
# rule refuses a request that uses it, so an answer under it is paired with its request
# by position (a batch's answers keep request order), never with another request's id.
_TRANSPORT_ERROR_ID = "loom-transport"


# Synthetic tools — not backed by an Operation, defined directly here.
# `loom_activate` can append a startup pack to the base primer from the `loom` prompt.
_LOOM_ACTIVATE_TOOL_NAME = "loom_activate"
_LOOM_SEARCH_TOOL_NAME = "loom_search"


# MCP tool annotations — hints (not enforcement; authz in _call_tool is the
# security boundary) derived from registry metadata so new ops inherit them.
_DESTRUCTIVE_NAME_TOKENS: frozenset[str] = frozenset(
    {"delete", "remove", "redact", "purge", "erase", "erasure", "clear"}
)
# Reads even when the group carries a destructive token (erasure.status /
# erasure.export report on erasure, they don't destroy anything).
_READ_SHAPED_VERBS: frozenset[str] = frozenset({"get", "list", "status", "export", "history"})


# ============================================================
# MCP prompts / resources — discoverable activation surfaces
# ============================================================

_LOOM_PROMPT_NAME = "loom"
_LOOM_PRIMER_RESOURCE_URI = "loom://primer"

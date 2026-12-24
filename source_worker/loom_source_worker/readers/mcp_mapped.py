"""The mapped reader's protocol transport: each call of a mapping is one tool call of a
protocol server, through a `ToolCaller`.

Beside an account host the caller is the host's channel (`host_backend`). As a service,
it is a minimal session with the profile's server at its origin (`upstream_mcp`), which
the profile's credential reaches alone: `{"reader": "mcp_mapped", "origin": ...,
"path": ..., "mapping": {...}}`.

Every tool the mapping names is pinned: before its first call the reader lists the
server's tools once, and a tool that is missing, not advertised read-only or advertised
under another definition than the mapping pins refuses the turn with `mapping_changed`.
A tool the mapping does not name is never called. An advertised hint grants nothing.

A mapping whose `api_version` the server reports in `serverInfo` has it compared before
the tools are listed, by a session that learns it (`sync_types.ServesVersion`): another
version ends the turn `api_version_changed`. A host's channel and a recording report
none, and are held to the tool pins alone.
"""

from __future__ import annotations

import asyncio
import logging
from collections import abc
from collections.abc import Awaitable, Callable
from typing import TYPE_CHECKING, Any

import httpx

from .._mcp_transport import resolve_public_address
from .._syntax import canonical
from ..mapping import PLACEHOLDER, Call, Mapping, ToolCall, definition_digest, fill
from ..mapping_read import size, transport
from ..sync_binding import SyncBinding
from ..sync_types import (
    ONE_DOCUMENT,
    ReaderError,
    ServesVersion,
    SourceReader,
    ToolCaller,
    ToolDefinition,
    ToolResult,
)
from ..upstream_http import REQUEST_TIMEOUT_S, PinnedOrigin, Resolver, is_path
from ..upstream_mcp import McpSession
from .mapped import MappedReader, Reply, bound_reader, check_version, profiled_mapping

if TYPE_CHECKING:
    from ..service_backend import Profile

log = logging.getLogger(__name__)


async def _advertised(caller: ToolCaller) -> dict[str, ToolDefinition]:
    """The tools the caller advertises, by name; a name advertised twice refuses."""
    advertised: dict[str, ToolDefinition] = {}
    for tool in await caller.list_tools():
        if tool.name in advertised:
            raise ReaderError("mapping_changed")
        advertised[tool.name] = tool
    return advertised


def _sized(result: ToolResult, most: int) -> ToolResult:
    """`result`, refused `too_large` when its texts and structured content pass `most`
    bytes."""
    try:
        total = sum(map(size, result.texts))
        if result.structured is not None:
            total += len(canonical(result.structured))
    except (TypeError, ValueError):
        raise ReaderError("protocol") from None
    if total > most:
        raise ReaderError("too_large")
    return result


class McpBinder:
    """`Binder` over `caller`: a call of the mapping is a call of the tool it names,
    its arguments filled from the template. A mapping with an HTTP call is refused with
    `ValueError`."""

    def __init__(self, mapping: Mapping, caller: ToolCaller) -> None:
        if transport(mapping) != "tool":
            raise ValueError("the mcp_mapped reader calls tools only")
        self._mapping, self._caller = mapping, caller
        # Each tool with every definition a call of the mapping pins it by.
        self._pins: dict[str, set[str]] = {}
        for call in mapping.calls():
            assert isinstance(call, ToolCall)  # checked above
            self._pins.setdefault(call.tool, set()).add(call.definition_sha256)

    async def verify(self, deadline: float) -> None:
        """Refuse `api_version_changed` when the server names another version than the
        mapping's, and `mapping_changed` unless every tool the mapping names is
        advertised read-only, under the definition each of its calls pins. A session or
        a listing that fails for a code of one document is `upstream_unavailable`: it
        reads no document, and counted on the document whose call it came first in, it
        would repeat for every other one while the turn ended without an error."""
        version, caller = self._mapping.api_version, self._caller
        try:
            if version is not None and version.server_info and isinstance(caller, ServesVersion):
                check_version(version.value, await caller.server_version(deadline))
            advertised = await _advertised(caller)
        except ReaderError as e:
            if e.code not in ONE_DOCUMENT:
                raise
            log.warning(
                "the session or tool listing was refused with %s: upstream_unavailable", e.code
            )
            raise ReaderError("upstream_unavailable") from None
        for tool, pinned in self._pins.items():
            found = advertised.get(tool)
            if found is None or found.read_only is not True:
                raise ReaderError("mapping_changed")
            if {definition_digest(found)} != pinned:
                raise ReaderError("mapping_changed")

    async def call(
        self,
        call: Call,
        values: abc.Mapping[str, Any],
        deadline: float,
        *,
        marker: str = PLACEHOLDER,
        at: str = "",
    ) -> Reply:
        # The walk names only the mapping's tools: anything else is a defect, refused.
        if not isinstance(call, ToolCall) or call.tool not in self._pins or at:
            raise ReaderError("tool_not_allowed")
        arguments = fill(call.arguments, values, marker)
        result = await self._caller.call_tool(call.tool, arguments, deadline=deadline)
        _sized(result, self._mapping.limits.max_result_bytes)
        refusal = ReaderError("protocol") if result.is_error else None
        return Reply(result.structured, result.texts, result.is_error, refusal)


def mcp_reader(
    mapping: Mapping, caller: ToolCaller, *, items: list[str], scope: str, **options: Any
) -> MappedReader:
    """The mapped reader of `mapping` over `caller`."""
    return MappedReader(mapping, McpBinder(mapping, caller), items=items, scope=scope, **options)


class McpSite:
    """The reader class of a mapped profile over a protocol server: `origin`, an
    optional `credential_file` or `credential` block, the server's `path` at the origin
    and the `mapping`. A profile it does not admit raises `ValueError`. `transport`,
    `resolve` and `sleep` are what each request is sent with, the origin's name resolved
    with and a wait of the mapping's pacing waited with; `call_timeout_s` bounds each
    call."""

    def __init__(
        self,
        profile: Profile,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
        resolve: Resolver = resolve_public_address,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        call_timeout_s: float = REQUEST_TIMEOUT_S,
    ) -> None:
        self._mapping = profiled_mapping(profile, "tool", own_keys=frozenset({"path"}))
        # The upstream API version the mapping was reviewed against, which a
        # qualification report names.
        self.api_version = self._mapping.approved_api_version
        path = profile.config.get("path")
        if not isinstance(path, str) or not is_path(path) or "?" in path:
            raise ValueError("an mcp_mapped profile names the server's path at its origin")
        assert profile.upstream is not None  # checked by `profiled_mapping`
        self._upstream, self._path = profile.upstream, path
        self._transport, self._resolve, self._sleep = transport, resolve, sleep
        self._owns_transport = transport is None
        self._call_timeout_s = call_timeout_s

    async def aclose(self) -> None:
        """Close the transport this class built. One it was given stays open."""
        if self._owns_transport and self._transport is not None:
            transport, self._transport = self._transport, None
            await transport.aclose()

    def reader(self, binding: SyncBinding) -> SourceReader:
        if self._transport is None:
            # Built on the first turn: `--check` opens nothing.
            self._transport = httpx.AsyncHTTPTransport(retries=0, trust_env=False)
        upstream = self._upstream
        origin = PinnedOrigin(upstream.origin, self._transport, self._resolve, self._sleep)
        session = McpSession(
            origin,
            self._path,
            token=upstream.token if upstream.sends_credential else None,
            limit=self._mapping.limits.max_result_bytes,
            call_timeout_s=self._call_timeout_s,
        )
        return bound_reader(
            self._mapping,
            McpBinder(self._mapping, session),
            binding,
            sleep=self._sleep,
            call_timeout_s=self._call_timeout_s,
        )

"""The backend of a worker that runs beside an account host.

The host adds the credential of every tool call, so the backend holds none: the two
functions the host supplies are its whole reach. It serves one home namespace and the
connections the host allowed for indexing, and refuses a source outside them before a
tool is listed or called.
"""

from __future__ import annotations

import asyncio
import logging
import re
from collections.abc import Awaitable, Callable
from typing import Any

from .conformance.fake_upstream import Faults, Recorded
from .conformance.harness import Subject
from .mapping import Mapping
from .readers.mapped import Binder, MappedOperation, bound_reader, spacing_of
from .readers.mcp_mapped import McpBinder, mcp_reader
from .sync_binding import SyncBinding
from .sync_types import ReaderError, SourceReader, ToolDefinition, ToolResult
from .upstream_http import REQUEST_TIMEOUT_S, Spacing, loop_time

log = logging.getLogger(__name__)

# The reader a source's assignment names for this backend.
READER = "mcp_mapped"
# A connection id at the worker: the stricter of the server's bound and this one.
_REF = re.compile(r"[a-z0-9][a-z0-9-]{0,31}")

# The host's two functions: `call_tool(ref, tool, arguments)` and `list_tools(ref)`.
# Each raises `ReaderError` with one of the reader's codes, and nothing else.
CallTool = Callable[[str, str, dict[str, Any]], Awaitable[ToolResult]]
ListTools = Callable[[str], Awaitable[list[ToolDefinition]]]
# The spacing of each connection's calls under each mapping, by (ref, profile digest).
Spacings = dict[tuple[str, str], Spacing]


async def guarded[*A, T](function: Callable[[*A], Awaitable[T]], *arguments: *A) -> T:
    """The answer of `function(*arguments)`, one call of a host function. Whatever it
    raises besides `ReaderError`, when it is called or when its answer is awaited, is
    `upstream_unavailable`: the turn fails and backs off, nothing is read or retired,
    and none of the host's own text reaches a log."""
    try:
        return await function(*arguments)
    except ReaderError:
        raise
    except Exception as e:  # noqa: BLE001 — a host function's own error ends the turn by a code
        log.warning("a host function raised %s: upstream_unavailable", type(e).__name__)
        raise ReaderError("upstream_unavailable") from None


class _Connection:
    """`ToolCaller` for one connection of the host. The reader holds each call to its
    deadline, so the host's functions are given none."""

    def __init__(self, ref: str, call_tool: CallTool, list_tools: ListTools) -> None:
        self._ref, self._call_tool, self._list_tools = ref, call_tool, list_tools

    async def list_tools(self, *, deadline: float) -> list[ToolDefinition]:
        return await guarded(self._list_tools, self._ref)

    async def call_tool(
        self, name: str, arguments: dict[str, Any], *, deadline: float
    ) -> ToolResult:
        return await guarded(self._call_tool, self._ref, name, arguments)


class HostBackend:
    """`SyncBackend` beside an account host. `mappings` are the read mappings the host
    holds, by digest, each one whose every call is a tool call (`host.load_mappings`
    leaves out the rest); `allowed_refs` the connections it allowed for indexing;
    `home_namespace` the one namespace whose sources this worker syncs;
    `call_timeout_s` how long one tool call of a turn lasts at most, the first with the
    tool listing it starts with. A mapping's pacing holds for each connection across
    the readers of a turn, its live checks included, and from one turn to the next: the
    backend runs one turn at a time. `spacings` holds the spacing of each connection
    under each mapping, which the backend fills, and from which it drops the spacing of
    a connection it no longer allows or a mapping it no longer holds; a run beside a
    host gives the one its job keeps, so the pace holds from one run to the next too. A
    spacing reads `clock`, the clock of the turns' deadlines, and waits with `sleep`."""

    def __init__(
        self,
        call_tool: CallTool,
        list_tools: ListTools,
        *,
        mappings: dict[str, Mapping],
        allowed_refs: frozenset[str],
        home_namespace: str,
        call_timeout_s: float = REQUEST_TIMEOUT_S,
        spacings: Spacings | None = None,
        clock: Callable[[], float] = loop_time,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        self._call_tool, self._list_tools = call_tool, list_tools
        self._mappings = dict(mappings)
        self._allowed_refs = allowed_refs
        self._home_namespace = home_namespace
        self._call_timeout_s = call_timeout_s
        self._spacings: Spacings = {} if spacings is None else spacings
        for ref, held in list(self._spacings):
            if ref not in allowed_refs or held not in self._mappings:
                del self._spacings[ref, held]
        self._clock, self._sleep = clock, sleep

    def _allowed(self, ref: str) -> bool:
        return ref in self._allowed_refs and _REF.fullmatch(ref) is not None

    def _connection(self, binding: SyncBinding) -> _Connection:
        """The host's connection the binding names; `tool_not_allowed` for one the host
        did not allow, or a source outside the home namespace."""
        if not self._allowed(binding.ref) or binding.namespace != self._home_namespace:
            raise ReaderError("tool_not_allowed")
        return _Connection(binding.ref, self._call_tool, self._list_tools)

    def _spacing(self, binding: SyncBinding, mapping: Mapping) -> Spacing:
        """The spacing of the calls of the binding's connection under `mapping`, which an
        earlier run may have made, each call ended by this backend's call timeout."""
        key = (binding.ref, binding.profile_digest)
        spacing = self._spacings.get(key)
        if spacing is None:
            spacing = self._spacings[key] = spacing_of(
                mapping, clock=self._clock, sleep=self._sleep
            )
        spacing.timeout_s = self._call_timeout_s
        return spacing

    async def bind(self, binding: SyncBinding) -> SourceReader:
        connection = self._connection(binding)
        mapping = self._mappings.get(binding.profile_digest)
        if mapping is None:
            raise ReaderError("mapping_changed")
        spacing = self._spacing(binding, mapping)
        return bound_reader(mapping, McpBinder(mapping, connection), binding, spacing=spacing)

    async def still_bound(self, binding: SyncBinding) -> bool:
        return self._allowed(binding.ref)

    def link_pattern(self, binding: SyncBinding) -> str:
        """The link pattern the bound mapping declares; '' for none."""
        mapping = self._mappings.get(binding.profile_digest)
        return (mapping.link_pattern or "") if mapping is not None else ""

    def declared_contract(self, binding: SyncBinding) -> dict[str, Any] | None:
        """The contract the bound mapping's `conformance` block declares; None for none."""
        mapping = self._mappings.get(binding.profile_digest)
        conformance = mapping.conformance if mapping is not None else None
        if conformance is None or conformance.contract is None:
            return None
        return conformance.contract.wire()

    def qualification_plan(self, binding: SyncBinding) -> Subject | None:
        """The bound mapping as the conformance harness qualifies it: over a recorded
        epoch, a reader of the mapping and its live operations, which call the
        recording's tools with no delay between them, the reader bound to the container
        item the recording lists and reading its clock at the recording's time; live, the
        reader `bind` answers and operations that call the bound connection at the pace
        of that reader. A host's turn runs on a person's connection, so its credential
        mode is `connected`. None for a mapping with no `conformance` block."""
        mapping = self._mappings.get(binding.profile_digest)
        if mapping is None or mapping.conformance is None:
            return None
        listed = mapping.listing is not None

        async def make_reader(upstream: Recorded | None, faults: Faults) -> SourceReader:
            if upstream is None:
                return await self.bind(binding)
            items = (upstream.scope,) if upstream.scope else binding.items
            return mcp_reader(
                mapping,
                upstream.caller(faults),
                items=[] if listed else list(items),
                scope=items[0] if listed and items else "",
                now=upstream.now,
                spacing=Spacing(timeout_s=self._call_timeout_s, clock=self._clock),
            )

        def binder_of(upstream: Recorded | None) -> Binder:
            caller = self._connection(binding) if upstream is None else upstream.caller()
            return McpBinder(mapping, caller)

        spacing = self._spacing(binding, mapping)
        return Subject(
            spec_digest=binding.profile_digest,
            conformance=mapping.conformance,
            make_reader=make_reader,
            credential_mode="connected",
            live_ops=tuple(
                MappedOperation(op, mapping, binder_of, spacing=spacing) for op in mapping.live_ops
            ),
            link_pattern=mapping.link_pattern or "",
            api_version=mapping.approved_api_version,
        )

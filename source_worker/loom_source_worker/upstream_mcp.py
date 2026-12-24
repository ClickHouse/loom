"""A minimal client of one protocol server over its streamable HTTP endpoint, built on
the pinned call of `upstream_http`, for the sync worker. It imports no protocol SDK, so
the worker loads no HTTP server.

A session lists the server's tools and calls them, nothing else. It opens with
`initialize` and the `initialized` notice, then sends each request with the protocol
version the server answered and the session id it gave, if any. An answer is one JSON
body, or an event stream read up to the event that answers the request. Every request
ends by its deadline and is read to a bound, and starts `interval_s` after the one before
it started at the soonest, so the requests that open the session and list its tools keep
the upstream's rate as its tool calls do. A failure raises `ReaderError` with the
reader's code; no text of the server leaves the session.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Awaitable, Callable
from typing import Any, Final, NoReturn

from ._syntax import visible_ascii
from .sync_types import ReaderError, ToolDefinition, ToolResult
from .upstream_http import (
    AGENT,
    REQUEST_TIMEOUT_S,
    Answer,
    PinnedOrigin,
    Token,
    classify,
    is_path,
    media_type,
)

# The protocol versions the session speaks, the newest first: it asks for that one.
PROTOCOL_VERSIONS: Final = ("2025-06-18", "2025-03-26")
# The bytes of an answer that is no tool result, and the pages of the tool list, read at
# most.
LIST_BYTES: Final = 4 * 1024 * 1024
TOOL_PAGES: Final = 16
# The bytes of a tool result's answer, past the result's own bound: the envelope and the
# escaping of its JSON.
ENVELOPE_BYTES: Final = 64 * 1024
_ACCEPT: Final = "application/json, text/event-stream"
# The codes of a status that end the turn: the endpoint itself refused, so no document
# is at fault.
_ENDPOINT_CODES: Final = frozenset({"denied", "not_found", "protocol"})


class _Body:
    """The body of one answer as it arrives, read until it holds the answer to the
    request `request_id`: an event stream stops being read at the event that holds it,
    and a JSON body is read whole."""

    def __init__(self, request_id: int) -> None:
        self._id = request_id
        self.data = bytearray()
        # The stream with its carriage returns dropped, and how far its events were read.
        self._stream = bytearray()
        self._read = 0
        self.event: dict[str, Any] | None = None

    def feed(self, chunk: bytes) -> bool:
        self.data += chunk
        self._stream += chunk.replace(b"\r", b"")
        while self.event is None and (end := self._stream.find(b"\n\n", self._read)) >= 0:
            lines = bytes(self._stream[self._read : end]).split(b"\n")
            self._read = end + 2
            data = b"\n".join(
                line.removeprefix(b"data:").removeprefix(b" ")
                for line in lines
                if line.startswith(b"data:")
            )
            message = _message(data) if data else None
            if message is not None and message.get("id") == self._id:
                self.event = message
        return self.event is None


def _message(data: bytes) -> dict[str, Any] | None:
    try:
        message = json.loads(data)
    except (ValueError, RecursionError):
        return None
    return message if isinstance(message, dict) else None


def _refuse(answer: Answer) -> NoReturn:
    """Raise for an answer of the endpoint that is no success. A code that would cost
    one document is `upstream_unavailable`: the endpoint itself refused."""
    refusal = classify(answer) or ReaderError("protocol")
    if refusal.code in _ENDPOINT_CODES:
        raise ReaderError("upstream_unavailable")
    raise refusal


def _definition(entry: Any) -> ToolDefinition:
    """A tool as one entry of `tools/list` advertises it."""
    if not isinstance(entry, dict):
        raise ReaderError("protocol")
    name, schema, output = entry.get("name"), entry.get("inputSchema"), entry.get("outputSchema")
    annotations = entry.get("annotations")
    hint = annotations.get("readOnlyHint") if isinstance(annotations, dict) else None
    if not isinstance(name, str) or not name or not isinstance(schema, dict):
        raise ReaderError("protocol")
    if output is not None and not isinstance(output, dict):
        raise ReaderError("protocol")
    return ToolDefinition(name, schema, output, hint is True)


class McpSession:
    """`ToolCaller` for the server at `path` of `origin`, for one turn. `token` answers
    the bearer token each request carries; `limit` is the bound of one tool result. A
    tool call ends by the deadline it is given, and a tool listing, which
    `ToolCaller.list_tools` gives none, `call_timeout_s` after it starts. Each request
    starts `interval_s` after the one before it started at the soonest, waited with
    `sleep`."""

    def __init__(
        self,
        origin: PinnedOrigin,
        path: str,
        *,
        token: Token | None = None,
        limit: int,
        call_timeout_s: float = REQUEST_TIMEOUT_S,
        interval_s: float = 0.0,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        if not is_path(path) or "?" in path:
            raise ValueError("a server's path is a path at its origin")
        self._origin, self._path, self._token = origin, path, token
        self._limit, self._call_timeout_s = limit, call_timeout_s
        self._interval_s, self._sleep = interval_s, sleep
        # When the next request may start, on the running loop's clock.
        self._next = 0.0
        self._version: str | None = None
        self._session = ""
        self._sent = 0

    async def list_tools(self) -> list[ToolDefinition]:
        deadline = asyncio.get_running_loop().time() + self._call_timeout_s
        tools: list[ToolDefinition] = []
        params: dict[str, Any] = {}
        for _ in range(TOOL_PAGES):
            page = await self._request("tools/list", params, deadline, LIST_BYTES)
            listed, following = page.get("tools"), page.get("nextCursor")
            if not isinstance(listed, list):
                raise ReaderError("protocol")
            tools += map(_definition, listed)
            if not following:
                return tools
            if not isinstance(following, str) or following == params.get("cursor"):
                raise ReaderError("protocol")
            params = {"cursor": following}
        raise ReaderError("protocol")

    async def call_tool(
        self, name: str, arguments: dict[str, Any], *, deadline: float
    ) -> ToolResult:
        result = await self._request(
            "tools/call",
            {"name": name, "arguments": arguments},
            deadline,
            2 * self._limit + ENVELOPE_BYTES,
        )
        content = result.get("content", [])
        if not isinstance(content, list):
            raise ReaderError("protocol")
        texts = [
            block["text"]
            for block in content
            if isinstance(block, dict)
            and block.get("type") == "text"
            and isinstance(block.get("text"), str)
        ]
        return ToolResult(result.get("structuredContent"), texts, result.get("isError") is True)

    async def _request(
        self, method: str, params: dict[str, Any], deadline: float, limit: int
    ) -> dict[str, Any]:
        """The result of one request, the session opened first."""
        if self._version is None:
            await self._open(deadline)
        return await self._send(method, params, deadline, limit)

    async def _open(self, deadline: float) -> None:
        hello = {
            "protocolVersion": PROTOCOL_VERSIONS[0],
            "capabilities": {},
            "clientInfo": {"name": AGENT, "version": "1"},
        }
        answer = await self._send("initialize", hello, deadline, LIST_BYTES)
        version = answer.get("protocolVersion")
        if version not in PROTOCOL_VERSIONS:
            raise ReaderError("protocol")
        self._version = version
        await self._spaced(deadline)
        sent = await self._origin.request(
            "POST",
            self._path,
            limit=0,
            deadline=deadline,
            headers=self._headers(),
            json_body={"jsonrpc": "2.0", "method": "notifications/initialized"},
            token=self._token,
            every_status=True,
        )
        if sent.status not in (200, 202, 204):
            _refuse(sent)

    async def _spaced(self, deadline: float) -> None:
        """Wait until the next request may start; `timeout` when that is not before
        `deadline`."""
        if not self._interval_s:
            return
        now = asyncio.get_running_loop().time()
        due = max(now, self._next)
        if due >= deadline:
            raise ReaderError("timeout")
        if due > now:
            await self._sleep(due - now)
        self._next = due + self._interval_s

    def _headers(self) -> dict[str, str]:
        headers = {"accept": _ACCEPT}
        if self._version is not None:
            headers["mcp-protocol-version"] = self._version
        if self._session:
            headers["mcp-session-id"] = self._session
        return headers

    async def _send(
        self, method: str, params: dict[str, Any], deadline: float, limit: int
    ) -> dict[str, Any]:
        self._sent += 1
        request_id = self._sent
        body = _Body(request_id)
        await self._spaced(deadline)
        answer = await self._origin.request(
            "POST",
            self._path,
            limit=limit,
            deadline=deadline,
            headers=self._headers(),
            json_body={"jsonrpc": "2.0", "id": request_id, "method": method, "params": params},
            token=self._token,
            feed=body.feed,
        )
        if answer.status != 200:
            _refuse(answer)
        if answer.cut:
            raise ReaderError("too_large")
        if method == "initialize":
            session = answer.headers.get("mcp-session-id", "")
            if session and not visible_ascii(session, 1024):
                raise ReaderError("protocol")
            self._session = session
        kind = media_type(answer.headers)
        if kind == "text/event-stream":
            message = body.event
        elif kind == "application/json":
            message = _message(bytes(body.data))
        else:
            message = None
        if message is None or message.get("id") != request_id:
            raise ReaderError("protocol")
        result = message.get("result")
        if not isinstance(result, dict):
            # A JSON-RPC error is no result: its text stays in the session.
            raise ReaderError("protocol")
        return result

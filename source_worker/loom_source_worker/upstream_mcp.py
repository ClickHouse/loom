"""A minimal client of one protocol server over its streamable HTTP endpoint, built on
the pinned call of `upstream_http`, for the sync worker. It imports no protocol SDK, so
the worker loads no HTTP server.

A session lists the server's tools and calls them, nothing else. It opens with
`initialize` and the `initialized` notice, then sends each request with the protocol
version the server answered and the session id it gave, if any. It keeps the version the
server names in `serverInfo` (`server_version`). An answer is one JSON body, or an event
stream read up to the event that answers the request. Every request waits for its start
by the session's `Spacing`, so the requests that open the session and list its tools
keep the upstream's rate as its tool calls do, and then ends by its own deadline, which
starts once that wait is over, and is read to a bound. A request whose wait would reach
the deadline of the listing or call it serves is not sent (`sync_types.StepSpent`). A
failure raises `ReaderError` with the reader's code; no text of the server leaves the
session.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from typing import Any, Final, NoReturn

from ._syntax import visible_ascii
from .sync_types import ReaderError, ToolDefinition, ToolResult
from .upstream_http import (
    AGENT,
    Answer,
    PinnedOrigin,
    Spacing,
    Token,
    classify,
    media_type,
)

# The protocol versions the session speaks, the newest first: it asks for that one. The
# tool listing and the tool call it reads are the same in each.
PROTOCOL_VERSIONS: Final = ("2025-11-25", "2025-06-18", "2025-03-26")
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
    and a JSON body is read whole. A message of the stream that names a `method` is a
    request or a notice of the server's own, whose id the server numbers itself, so it
    answers no request even under the same id. `data` is the body with its carriage
    returns dropped: a line of an event stream may end with one, and in JSON one is
    whitespace outside a string and never written inside one, so no valid body reads
    otherwise."""

    def __init__(self, request_id: int) -> None:
        self._id = request_id
        self.data = bytearray()
        # Where the event being read starts in `data`.
        self._read = 0
        self.event: dict[str, Any] | None = None

    def feed(self, chunk: bytes) -> bool:
        # Only the new bytes, and the line end right before them, can end an event: the
        # bytes before were searched when they came.
        start = max(self._read, len(self.data) - 1)
        self.data += chunk.replace(b"\r", b"")
        while self.event is None and (end := self.data.find(b"\n\n", start)) >= 0:
            lines = bytes(self.data[self._read : end]).split(b"\n")
            self._read = start = end + 2
            data = b"\n".join(
                line.removeprefix(b"data:").removeprefix(b" ")
                for line in lines
                if line.startswith(b"data:")
            )
            message = _message(data) if data else None
            if message is not None and message.get("id") == self._id and "method" not in message:
                self.event = message
        return self.event is None


def _message(data: bytes) -> dict[str, Any] | None:
    try:
        message = json.loads(data)
    except (ValueError, RecursionError):
        return None
    return message if isinstance(message, dict) else None


def _refuse(answer: Answer, *, keep: bool) -> NoReturn:
    """Raise for an answer of the endpoint that is no success. Unless `keep`, a code
    that would cost one document is `upstream_unavailable`: the endpoint itself refused."""
    refusal = classify(answer) or ReaderError("protocol")
    if not keep and refusal.code in _ENDPOINT_CODES:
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
    """`ToolCaller` for the server at `path` of `origin`, a path `McpSite` checked, for
    one turn. `token` answers the bearer token each request carries, and
    `credential_headers` are the headers each carries in its place; `limit` is the
    bound of one tool result. `spacing` says when each request starts and by when it
    ends; the requests of a tool listing or call, the ones that open the session
    included, end by the deadline it is given as well.

    A caller that makes one call passes `keep_refusals`, so the endpoint's own refusal
    keeps its code (a 403 stays `denied`), and `wire_bytes`, which bounds the bytes of
    every answer of the session together, past which an answer is `too_large`."""

    def __init__(
        self,
        origin: PinnedOrigin,
        path: str,
        *,
        token: Token | None = None,
        credential_headers: Mapping[str, str] | None = None,
        limit: int,
        spacing: Spacing,
        keep_refusals: bool = False,
        wire_bytes: int | None = None,
    ) -> None:
        self._origin, self._path, self._token = origin, path, token
        self._credential_headers = credential_headers
        self._limit, self._spacing = limit, spacing
        self._keep_refusals = keep_refusals
        # The bytes its answers may still hold; None for no bound past each answer's own.
        self._wire_left = wire_bytes
        self._version: str | None = None
        self._session = ""
        self._sent = 0
        self._server_version = ""

    async def server_version(self, deadline: float) -> str:
        """`sync_types.ServesVersion`: the version `serverInfo` named when the session
        opened, the session opened first; '' when it named none."""
        if self._version is None:
            await self._open(deadline)
        return self._server_version

    async def list_tools(self, *, deadline: float) -> list[ToolDefinition]:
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
        info = answer.get("serverInfo")
        named = info.get("version") if isinstance(info, dict) else None
        self._server_version = named if isinstance(named, str) else ""
        self._version = version
        async with self._spacing.slot(deadline) as ends:
            sent = await self._origin.request(
                "POST",
                self._path,
                limit=0,
                deadline=ends,
                headers=self._headers(),
                json_body={"jsonrpc": "2.0", "method": "notifications/initialized"},
                token=self._token,
                credential_headers=self._credential_headers,
                every_status=True,
            )
        if sent.status not in (200, 202, 204):
            _refuse(sent, keep=self._keep_refusals)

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
        if self._wire_left is not None:
            limit = min(limit, self._wire_left)
        async with self._spacing.slot(deadline) as ends:
            answer = await self._origin.request(
                "POST",
                self._path,
                limit=limit,
                deadline=ends,
                headers=self._headers(),
                json_body={"jsonrpc": "2.0", "id": request_id, "method": method, "params": params},
                token=self._token,
                credential_headers=self._credential_headers,
                feed=body.feed,
            )
        if self._wire_left is not None:
            self._wire_left -= len(body.data)
        if answer.status != 200:
            _refuse(answer, keep=self._keep_refusals)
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

"""Scripted upstreams of the mapped readers' tests: an HTTP origin, and a protocol server
at an origin. Each is the reader's transport, resolver and sleep, so no test sends a
request over the network or waits out a pace. A test that waits for a deadline waits a
fraction of a second in real time."""

from __future__ import annotations

import asyncio
import ipaddress
import json
import os
from collections.abc import AsyncIterator, Callable
from pathlib import Path
from typing import Any

import httpx
from loom_source_worker.mapping import definition_digest, load
from loom_source_worker.readers.mapped import MappedReader
from loom_source_worker.readers.mcp_mapped import mcp_reader
from loom_source_worker.service_backend import Profile, parse_profile
from loom_source_worker.sync_binding import SyncBinding
from loom_source_worker.sync_types import SourceReader, ToolDefinition, ToolResult
from loom_source_worker.upstream_http import loop_time

ORIGIN = "https://pages.example.com"
# The address the origin's name resolves to: a public one that no test connects to.
PIN = ipaddress.IPv6Address("2600::10")
# The protocol server's path at the origin.
PATH = "/mcp"
TOKEN = "tok-acme-7f3a"
DIGEST = "d" * 64

Answer = Callable[[httpx.Request], httpx.Response]


def bound_to(reader: str, mapping: dict[str, Any]) -> SyncBinding:
    """The source a mapping serves: listed, by time when its listing is, or the selected
    items `one` and `two` of a mapping with no listing."""
    listing = mapping.get("list")
    if listing is None:
        return binding(reader, selection="selected", items=("one", "two"))
    return binding(reader, changed_since=listing["changed_since"])


def binding(reader: str, **changed: Any) -> SyncBinding:
    """A listed source of one container item, `space`."""
    fields: dict[str, Any] = {
        "org": "acme",
        "namespace": "team",
        "name": "wiki",
        "source_id": "source-1",
        "reader": reader,
        "profile_digest": DIGEST,
        "ref": "docs",
        "generation": 1,
        "selection": "listed",
        "changed_since": False,
        "items": ("space",),
        **changed,
    }
    return SyncBinding(**fields)


def token_file(directory: Path) -> Path:
    """A secret file that holds `TOKEN`."""
    path = directory / "upstream-token"
    path.write_text(TOKEN + "\n")
    os.chmod(path, 0o400)
    return path


def profile(reader: str, mapping: dict[str, Any], **keys: Any) -> Profile:
    document = {"reader": reader, "origin": ORIGIN, "mapping": mapping, **keys}
    return parse_profile(json.dumps(document).encode())


class Clock:
    """A turn's clock that its sleep alone moves, started at the running loop's time so a
    deadline on it is one the loop's timeouts read too. `waits` are its sleeps."""

    def __init__(self) -> None:
        self.t = loop_time()
        self.waits: list[float] = []

    def __call__(self) -> float:
        return self.t

    async def sleep(self, seconds: float) -> None:
        self.waits.append(seconds)
        self.t += seconds


class Origin(httpx.AsyncBaseTransport):
    """The origin: `answer` answers each request. With `hangs` a request waits until it
    is cancelled, as an origin that never answers."""

    def __init__(self, answer: Answer) -> None:
        self.answer = answer
        self.hangs = False
        self.requests: list[httpx.Request] = []
        # When each request arrived, on `clock`: a test's clock, or the running loop's.
        self.clock: Callable[[], float] = loop_time
        self.times: list[float] = []
        self.waits: list[float] = []

    async def resolve(self, host: str) -> ipaddress.IPv6Address:
        return PIN

    async def sleep(self, seconds: float) -> None:
        self.waits.append(seconds)

    def targets(self) -> list[str]:
        """The path and query of every request, in order."""
        return [request.url.raw_path.decode() for request in self.requests]

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        self.times.append(self.clock())
        if self.hangs:
            await asyncio.Event().wait()
        return self.answer(request)

    def options(self, **more: Any) -> dict[str, Any]:
        """The reader class options that send through this origin."""
        return {"transport": self, "resolve": self.resolve, "sleep": self.sleep, **more}


def page_of(items: list[dict[str, Any]], size: int, cursor: str | None) -> dict[str, Any]:
    """The page of `items` at `cursor`, an index, `size` a page, with the next cursor."""
    start = int(cursor or 0)
    following = start + size
    return {
        "data": items[start:following],
        "next_token": str(following) if following < len(items) else None,
    }


def json_answer(value: Any, status: int = 200, **headers: str) -> httpx.Response:
    return httpx.Response(status, json=value, headers=headers)


# The limits of the mappings below.
LIMITS = {"max_result_bytes": 200_000, "max_text_bytes": 100_000, "max_pages_per_turn": 8}

# A version 2 mapping of a JSON pages API: a listing by cursor and a fetch of one page.
HTTP_MAPPING: dict[str, Any] = {
    "version": 2,
    "link_origins": [ORIGIN],
    "limits": dict(LIMITS),
    "fetch": {
        "http": {"path": ["v1", "pages", {"$value": "document_id"}]},
        "result": "structured",
        "id_path": "$.id",
        "title_path": "$.title",
        "text_path": "$.body",
        "link_path": "$.url",
        "modified_path": "$.updated_at",
        "media_type": "text/markdown",
    },
    "list": {
        "http": {
            "path": ["v1", "pages"],
            "query": {"token": {"$value": "cursor"}, "updated_since": {"$value": "since"}},
        },
        "result": "structured",
        "items_path": "$.data",
        "id_path": "$.id",
        "revision_path": "$.rev",
        "modified_path": "$.updated_at",
        "next_cursor_path": "$.next_token",
        "complete": True,
        "changed_since": True,
    },
    "removed": {"mode": "listing"},
}


class PagesApi:
    """The pages API `HTTP_MAPPING` reads: `pages` by id, listed `size` a page. A path
    in `refusals` answers that response instead, each time."""

    def __init__(self, ids: list[str], size: int = 2) -> None:
        self.pages = {
            page_id: {
                "id": page_id,
                "rev": "r1",
                "title": f"Page {page_id}",
                "body": f"The text of {page_id}.",
                "url": f"{ORIGIN}/p/{page_id}",
                "updated_at": "2026-03-01T10:00:00Z",
            }
            for page_id in ids
        }
        self.size = size
        self.refusals: dict[str, httpx.Response] = {}

    def __call__(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path in self.refusals:
            return self.refusals[path]
        if path == "/v1/pages":
            listed = [
                {key: page[key] for key in ("id", "rev", "updated_at")}
                for page in self.pages.values()
            ]
            return json_answer(page_of(listed, self.size, request.url.params.get("token")))
        page_id = path.removeprefix("/v1/pages/")
        if page_id in self.pages:
            return json_answer(self.pages[page_id])
        return json_answer({"error": "no such page"}, 404)


def tool(name: str, read_only: bool = True) -> ToolDefinition:
    return ToolDefinition(name, {"type": "object"}, {"type": "object"}, read_only)


def structured(value: Any) -> dict[str, Any]:
    """A tool result whose structured content is `value`."""
    return {"content": [{"type": "text", "text": json.dumps(value)}], "structuredContent": value}


def errored(text: str) -> dict[str, Any]:
    """A tool result that is an error, with one text."""
    return {"content": [{"type": "text", "text": text}], "isError": True}


class _Pieces(httpx.AsyncByteStream):
    """A body that arrives `size` bytes at a time."""

    def __init__(self, body: bytes, size: int) -> None:
        self._body, self._size = body, size

    async def __aiter__(self) -> AsyncIterator[bytes]:
        for start in range(0, len(self._body), self._size):
            yield self._body[start : start + self._size]


class ToolServer(Origin):
    """A protocol server at `PATH`: it opens a session in protocol `version`, lists
    `tools` and answers each call with `call(name, arguments)`, a tool result. With
    `stream` every answer is an event stream, after a notice that answers no request and
    a request of the server's own under the id of the request it answers; with `piece`
    every body arrives that many bytes at a time. `methods` are the methods it was
    sent, notices included."""

    def __init__(
        self, tools: list[ToolDefinition], call: Callable[[str, dict[str, Any]], dict[str, Any]]
    ) -> None:
        super().__init__(self._answer)
        self.tools, self.call = tools, call
        self.version = "2025-06-18"
        self.stream = False
        self.piece = 0
        self.methods: list[str] = []

    def entries(self) -> list[dict[str, Any]]:
        return [
            {
                "name": one.name,
                "description": "Reads pages.",
                "inputSchema": one.input_schema,
                "outputSchema": one.output_schema,
                "annotations": {"readOnlyHint": one.read_only},
            }
            for one in self.tools
        ]

    def _answer(self, request: httpx.Request) -> httpx.Response:
        assert request.url.path == PATH and request.method == "POST"
        message = json.loads(request.content)
        method = message["method"]
        self.methods.append(method)
        if "id" not in message:
            return httpx.Response(202)
        headers: dict[str, str] = {}
        if method == "initialize":
            result: dict[str, Any] = {
                "protocolVersion": self.version,
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "pages", "version": "1"},
            }
            headers["mcp-session-id"] = "session-1"
        elif method == "tools/list":
            result = {"tools": self.entries()}
        else:
            params = message["params"]
            result = self.call(params["name"], params["arguments"])
        body = {"jsonrpc": "2.0", "id": message["id"], "result": result}
        if self.stream:
            notice = {"jsonrpc": "2.0", "method": "notifications/progress"}
            ping = {"jsonrpc": "2.0", "id": message["id"], "method": "ping"}
            events = (
                f"event: message\r\ndata: {json.dumps(one)}\r\n\r\n" for one in (notice, ping, body)
            )
            content, headers["content-type"] = "".join(events).encode(), "text/event-stream"
        else:
            content, headers["content-type"] = json.dumps(body).encode(), "application/json"
        if not self.piece:
            return httpx.Response(200, content=content, headers=headers)
        return httpx.Response(200, headers=headers, stream=_Pieces(content, self.piece))


def tool_call(name: str, **arguments: Any) -> dict[str, Any]:
    """A call of `tool(name)`, pinned by its definition."""
    return {
        "tool": name,
        "definition_sha256": definition_digest(tool(name)),
        "arguments": arguments,
    }


# The tools a pages server advertises.
PAGE_TOOLS = [tool(name) for name in ("list", "spaces", "folders", "get", "comments", "labels")]


def tool_mapping(**changed: Any) -> dict[str, Any]:
    """A version 2 mapping of a pages server: a listing by cursor and a fetch."""
    raw: dict[str, Any] = {
        "version": 2,
        "link_origins": [ORIGIN],
        "limits": dict(LIMITS),
        "fetch": {
            **tool_call("get", id={"$value": "document_id"}),
            "result": "structured",
            "id_path": "$.id",
            "title_path": "$.title",
            "text_path": "$.body",
        },
        "list": {
            **tool_call("list", space={"$value": "scope"}, cursor={"$value": "cursor"}),
            "result": "structured",
            "items_path": "$.data",
            "id_path": "$.id",
            "revision_path": "$.rev",
            "next_cursor_path": "$.next_token",
            "complete": True,
            "changed_since": False,
        },
        "removed": {"mode": "listing"},
    }
    raw.update(changed)
    return raw


def page_record(page_id: str) -> dict[str, Any]:
    """The record a pages server's `get` answers for `page_id`."""
    return {"id": page_id, "rev": "r1", "title": f"Page {page_id}", "body": f"Text {page_id}."}


class PageTools:
    """The pages server's tools: `list` lists `ids` two a page by cursor, `get` answers
    one, `comments` and `labels` a value for one."""

    def __init__(self, ids: list[str]) -> None:
        self.ids = ids
        # A tool's answer in place of its own, by tool name.
        self.answers: dict[str, Callable[[dict[str, Any]], dict[str, Any]]] = {}

    def __call__(self, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        if name in self.answers:
            return self.answers[name](arguments)
        if name == "list":
            listed = [{"id": one, "rev": "r1"} for one in self.ids]
            return structured(page_of(listed, 2, arguments.get("cursor")))
        if name == "get":
            return structured(page_record(arguments["id"]))
        return structured({"data": [f"{name} of {arguments['id']}"]})


class Caller:
    """`ToolCaller` over `answer`: it advertises `tools`, and logs each call's tool and
    arguments in `calls`."""

    def __init__(
        self,
        answer: Callable[[str, dict[str, Any]], dict[str, Any]],
        tools: list[ToolDefinition] | None = None,
    ) -> None:
        self.answer, self.tools = answer, list(PAGE_TOOLS if tools is None else tools)
        self.calls: list[tuple[str, dict[str, Any]]] = []

    async def list_tools(self, *, deadline: float) -> list[ToolDefinition]:
        return list(self.tools)

    async def call_tool(
        self, name: str, arguments: dict[str, Any], *, deadline: float
    ) -> ToolResult:
        self.calls.append((name, arguments))
        result = self.answer(name, arguments)
        texts = [block["text"] for block in result["content"]]
        return ToolResult(result.get("structuredContent"), texts, result.get("isError") is True)

    def tools_called(self) -> list[str]:
        return [name for name, _ in self.calls]


def tool_reader(caller: Caller, raw: dict[str, Any]) -> MappedReader:
    """The mapped reader of the mapping `raw` over `caller`, listing the space `space`."""
    return mcp_reader(load(json.dumps(raw).encode()), caller, items=[], scope="space")


class Bound:
    """`SyncBackend` that binds every source to `reader`."""

    def __init__(self, reader: SourceReader) -> None:
        self.reader = reader

    async def bind(self, binding: SyncBinding) -> SourceReader:
        return self.reader

    async def still_bound(self, binding: SyncBinding) -> bool:
        return True

    def qualification_plan(self, binding: SyncBinding) -> None:
        return None

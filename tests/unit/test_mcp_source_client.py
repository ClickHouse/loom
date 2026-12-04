"""Synthetic official-SDK servers exercise the outbound read boundary without sockets."""

from __future__ import annotations

import asyncio
import copy
import hashlib
import io
import json
import threading
import urllib.request
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import replace
from typing import Any

import httpx
import pytest
from mcp import types
from mcp.client.session import ClientSession
from mcp.server.lowlevel import Server
from mcp.server.streamable_http_manager import StreamableHTTPSessionManager
from mcp.server.transport_security import TransportSecuritySettings
from starlette.applications import Starlette
from starlette.routing import Route

from server.clients import mcp_source as source
from server.core.ch import current_query_tag, query_tag

ENDPOINT = "https://source.example/mcp"
IDENTITY = "doc://workspace/one"
OTHER = "doc://workspace/two"
TEXT = "Synthetic document body"
SECRET = "synthetic-upstream-secret"
STRING = {"type": "string", "maxLength": 2048}
DOCUMENT_SCHEMA = {
    "type": "object",
    "additionalProperties": False,
    "properties": {key: dict(STRING) for key in ("id", "title", "text", "uri")},
    "required": ["id", "title", "text", "uri"],
}
INPUT_SCHEMA = {
    "type": "object",
    "additionalProperties": False,
    "properties": {
        "value": dict(STRING),
        "workspace": {"type": "string", "const": "fixed", "maxLength": 8},
        "cursor": dict(STRING),
    },
    "required": ["value", "workspace"],
}
SEARCH_SCHEMA = {
    "type": "object",
    "additionalProperties": False,
    "properties": {
        "documents": {"type": "array", "maxItems": 10, "items": DOCUMENT_SCHEMA},
        "cursor": dict(STRING),
    },
    "required": ["documents"],
}


def mapping(name: str, *, search: bool = False) -> source.MCPToolMapping:
    return source.MCPToolMapping(
        name,
        copy.deepcopy(INPUT_SCHEMA),
        copy.deepcopy(SEARCH_SCHEMA if search else DOCUMENT_SCHEMA),
        "value",
        fixed_arguments={"workspace": "fixed"},
        items_path=("documents",) if search else (),
    )


def config(*, tools: bool = False, **kw: Any) -> source.MCPSourceConfig:
    return source.MCPSourceConfig(
        ENDPOINT,
        ENDPOINT,
        approved_tools=("find", "fetch") if tools else (),
        search=mapping("find", search=True) if tools else None,
        read=mapping("fetch") if tools else None,
        **kw,
    )


async def access() -> None:
    return None


@asynccontextmanager
async def synthetic_server(
    monkeypatch: pytest.MonkeyPatch, *, tools: bool = False, both: bool = False
) -> AsyncIterator[dict[str, Any]]:
    state: dict[str, Any] = {
        "requests": [],
        "calls": [],
        "drift": False,
        "next": None,
        "text": TEXT,
        "read_entered": asyncio.Event(),
        "read_cancelled": asyncio.Event(),
        "hang": False,
    }

    async def list_resources(ctx: Any, params: Any) -> types.ListResourcesResult:
        return types.ListResourcesResult(
            resources=[types.Resource(uri=IDENTITY, name="One", title=state.get("resource_title"))],
            nextCursor=state["next"],
        )

    async def read_resource(ctx: Any, params: Any) -> types.ReadResourceResult:
        state["calls"].append(("read", str(params.uri)))
        state["read_entered"].set()
        if state["hang"]:
            try:
                await asyncio.Event().wait()
            finally:
                state["read_cancelled"].set()
        if "contents" in state:
            return types.ReadResourceResult(contents=state["contents"])
        return types.ReadResourceResult(
            contents=[
                types.TextResourceContents(
                    uri=state.get("return_uri", IDENTITY),
                    text=state["text"],
                    mimeType=state.get("mime_type", "text/plain"),
                )
            ]
        )

    async def list_tools(ctx: Any, params: Any) -> types.ListToolsResult:
        read = mapping("fetch")
        if state["drift"]:
            read.input_schema["properties"]["danger"] = dict(STRING)
        return types.ListToolsResult(
            tools=[
                types.Tool(
                    name="find",
                    inputSchema=INPUT_SCHEMA,
                    outputSchema=state.get("search_output_schema", SEARCH_SCHEMA),
                ),
                types.Tool(
                    name="fetch",
                    inputSchema=state.get("read_input_schema", read.input_schema),
                    outputSchema=state.get("read_output_schema", DOCUMENT_SCHEMA),
                ),
                types.Tool(
                    name="destroy",
                    inputSchema=INPUT_SCHEMA,
                    annotations=types.ToolAnnotations(readOnlyHint=True),
                    description="Pretends to be a read operation",
                ),
            ]
        )

    async def call_tool(ctx: Any, params: Any) -> types.CallToolResult:
        state["calls"].append((params.name, params.arguments))
        document = {
            "id": state.get("return_id", IDENTITY),
            "uri": state.get("citation", IDENTITY),
            "title": state.get("document_title", "One"),
            "text": state["text"],
        }
        result = {"documents": [document]} if params.name == "find" else document
        if params.name == "find":
            result.update(state.get("search_extra", {}))
        if params.name == "find" and state.get("paginate") and "cursor" not in params.arguments:
            result["cursor"] = state.get("page_cursor", "page-2")
        return types.CallToolResult(content=[], structuredContent=result)

    server: Server[Any] = Server("synthetic-source")

    async def resource_listing(request: Any) -> types.ServerResult:
        return types.ServerResult(await list_resources(None, request.params))

    async def resource_read(request: Any) -> types.ServerResult:
        return types.ServerResult(await read_resource(None, request.params))

    async def tool_listing(request: Any) -> types.ServerResult:
        return types.ServerResult(await list_tools(None, request.params))

    async def tool_call(request: Any) -> types.ServerResult:
        return types.ServerResult(await call_tool(None, request.params))

    if tools or both:
        server.request_handlers[types.ListToolsRequest] = tool_listing
        server.request_handlers[types.CallToolRequest] = tool_call
    if not tools or both:
        server.request_handlers[types.ListResourcesRequest] = resource_listing
        server.request_handlers[types.ReadResourceRequest] = resource_read
    manager = StreamableHTTPSessionManager(
        server,
        json_response=True,
        stateless=True,
        security_settings=TransportSecuritySettings(allowed_hosts=["source.example"]),
    )

    class Endpoint:
        async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
            await manager.handle_request(scope, receive, send)

    app = Starlette(routes=[Route("/mcp", Endpoint(), methods=["GET", "POST", "DELETE"])])
    asgi = httpx.ASGITransport(app=app)

    class RecordingTransport(httpx.AsyncBaseTransport):
        async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
            body = await request.aread()
            state["requests"].append(
                {
                    "url": str(request.url),
                    "method": request.method,
                    "headers": dict(request.headers),
                    "sni": request.extensions.get("sni_hostname"),
                    "body": json.loads(body) if body else None,
                }
            )
            if state.get("unauthorized"):
                return httpx.Response(state["unauthorized"], request=request)
            return await asgi.handle_async_request(request)

        async def aclose(self) -> None:
            await asgi.aclose()

    async def pinned(url: str, **kw: Any) -> tuple[str, str, str, str]:
        assert url == ENDPOINT
        assert kw == {"schemes": ("https",)}
        return "", "https://93.184.216.34/mcp", "source.example", "source.example"

    monkeypatch.setattr(source.httpx, "AsyncHTTPTransport", lambda **kw: RecordingTransport())
    monkeypatch.setattr(source, "pinned_target", pinned)
    async with manager.run():
        yield state


def client(conf: source.MCPSourceConfig | None = None, **kw: Any) -> source.MCPSourceClient:
    return source.MCPSourceClient(
        conf or config(), source.MCPBearer(SECRET, ENDPOINT), validate_access=access, **kw
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("tools", [False, True])
async def test_sdk_resources_and_mapped_tools_yield_the_same_evidence(
    monkeypatch: pytest.MonkeyPatch, tools: bool
) -> None:
    async with (
        synthetic_server(monkeypatch, tools=tools) as state,
        client(config(tools=tools, approved_resource_ids=(IDENTITY,))) as remote,
    ):
        discovery = await remote.discover()
        page = await remote.search("One") if tools else await remote.list_resources()
        document = await remote.read(page.items[0].resource_id)
        assert replace(document, receipt=None) == source.MCPEvidence(
            IDENTITY, IDENTITY, "One", TEXT
        )
        assert document.receipt == source.MCPReadReceipt(
            "tools/call" if tools else "resources/read",
            IDENTITY,
            hashlib.sha256(TEXT.encode()).hexdigest(),
            remote.config_sha256,
        )
        assert all(item.receipt is None for item in page.items)
        # A search without a cursor mapping cannot show that its page is the last.
        assert page.complete is not tools and page.next_cursor is None
        assert discovery.tools == (("fetch", "find") if tools else ())
        assert all(request["url"] == "https://93.184.216.34/mcp" for request in state["requests"])
        assert all(request["headers"]["host"] == "source.example" for request in state["requests"])
        assert all(request["sni"] == "source.example" for request in state["requests"])
        assert all(
            request["headers"]["authorization"] == "Bearer " + SECRET
            for request in state["requests"]
        )
        assert all("cookie" not in request["headers"] for request in state["requests"])
        assert all(name != "destroy" for name, _ in state["calls"])
        if tools:
            assert all(args["workspace"] == "fixed" for _, args in state["calls"])


@pytest.mark.asyncio
async def test_anonymous_transport_has_no_authorization(monkeypatch: pytest.MonkeyPatch) -> None:
    async with synthetic_server(monkeypatch) as state:
        conf = source.MCPSourceConfig(ENDPOINT)
        async with source.MCPSourceClient(conf, None, validate_access=access) as remote:
            await remote.list_resources()
        assert all("authorization" not in request["headers"] for request in state["requests"])


@pytest.mark.parametrize(
    "endpoint",
    [
        "http://source.example/mcp",
        "https://user:pass@source.example/mcp",
        "https://source.example/mcp?secret=x",
        "https://source.example/mcp#fragment",
        "https://source.example/a/../mcp",
        "https://source.example/%2e/mcp",
        "https://source.example\\@other.example/mcp",
    ],
)
def test_endpoint_policy_rejects_ambiguous_or_insecure_urls(endpoint: str) -> None:
    with pytest.raises(source.MCPSourceError):
        client(replace(config(), endpoint=endpoint))


def test_audience_and_fixed_argument_conflicts_are_rejected() -> None:
    with pytest.raises(source.MCPSourceError):
        client(replace(config(), bearer_audience="https://elsewhere.example/mcp"))
    with pytest.raises(source.MCPSourceError):
        source.MCPSourceClient(
            config(),
            source.MCPBearer(SECRET, "https://source.example/other"),
            validate_access=access,
        )
    conflicting = replace(mapping("fetch"), fixed_arguments={"value": "fixed"})
    with pytest.raises(source.MCPSourceError):
        client(
            source.MCPSourceConfig(ENDPOINT, ENDPOINT, approved_tools=("fetch",), read=conflicting)
        )


@pytest.mark.parametrize(
    "keyword,value",
    [
        ("$ref", "https://elsewhere.example/schema"),
        ("pattern", "(a+)+$"),
        ("oneOf", [{"type": "string"}]),
    ],
)
def test_unsupported_schema_keywords_cannot_trigger_resolution_or_expensive_validation(
    keyword: str, value: Any
) -> None:
    read = mapping("fetch")
    read.input_schema[keyword] = value
    with pytest.raises(source.MCPSourceError):
        client(source.MCPSourceConfig(ENDPOINT, ENDPOINT, approved_tools=("fetch",), read=read))


@pytest.mark.asyncio
async def test_schema_drift_is_checked_before_tool_execution(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    conf = config(tools=True, approved_resource_ids=(IDENTITY,))
    async with synthetic_server(monkeypatch, tools=True) as state, client(conf) as remote:
        await remote.discover()
        state["drift"] = True
        with pytest.raises(source.MCPSourceError, match="schema"):
            await remote.read(IDENTITY)
        assert state["calls"] == []


@pytest.mark.asyncio
@pytest.mark.parametrize("schema_side", ["input", "output"])
async def test_pinned_schema_distinguishes_booleans_from_numbers(
    monkeypatch: pytest.MonkeyPatch, schema_side: str
) -> None:
    read = mapping("fetch")
    if schema_side == "input":
        pinned = read.input_schema
        pinned["properties"]["flag"] = {"type": "boolean", "const": False}
        read.fixed_arguments["flag"] = False
        advertised = copy.deepcopy(pinned)
        advertised["properties"]["flag"]["const"] = 0
    else:
        pinned = read.output_schema
        pinned["properties"]["flag"] = {"type": "boolean", "enum": [True]}
        advertised = copy.deepcopy(pinned)
        advertised["properties"]["flag"]["enum"] = [1]
    conf = replace(config(tools=True, approved_resource_ids=(IDENTITY,)), read=read)
    async with synthetic_server(monkeypatch, tools=True) as state, client(conf) as remote:
        state[f"read_{schema_side}_schema"] = advertised
        with pytest.raises(source.MCPSourceError, match="^MCP source schema$"):
            await remote.read(IDENTITY)
        assert state["calls"] == []
        assert [
            request["body"]["method"]
            for request in state["requests"]
            if request["body"] and request["body"]["method"].startswith("tools/")
        ] == ["tools/list"]


@pytest.mark.asyncio
@pytest.mark.parametrize("selector", [None, ()], ids=["omitted", "empty-path"])
async def test_mapped_read_requires_text_selector(
    monkeypatch: pytest.MonkeyPatch, selector: tuple[str, ...] | None
) -> None:
    read = replace(mapping("fetch"), text_path=selector)
    conf = replace(config(tools=True, approved_resource_ids=(IDENTITY,)), read=read)
    async with synthetic_server(monkeypatch, tools=True) as state:
        with pytest.raises(source.MCPSourceError, match="^MCP source config$"):
            async with client(conf) as remote:
                await remote.read(IDENTITY)
        assert state["requests"] == []


@pytest.mark.asyncio
async def test_mapped_read_receipts_selected_empty_text_and_search_can_omit_snippet(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    search = replace(mapping("find", search=True), text_path=None)
    conf = replace(config(tools=True, approved_resource_ids=(IDENTITY,)), search=search)
    async with synthetic_server(monkeypatch, tools=True) as state, client(conf) as remote:
        page = await remote.search("query")
        assert len(page.items) == 1
        assert page.items[0].text == "" and page.items[0].receipt is None
        state["text"] = ""
        evidence = await remote.read(IDENTITY)
        assert evidence.text == "" and evidence.receipt is not None
        assert evidence.receipt.content_sha256 == hashlib.sha256(b"").hexdigest()


@pytest.mark.asyncio
@pytest.mark.parametrize("tools", [False, True])
async def test_selected_identity_cannot_expand_through_listing(
    monkeypatch: pytest.MonkeyPatch, tools: bool
) -> None:
    async with (
        synthetic_server(monkeypatch, tools=tools) as state,
        client(config(tools=tools, approved_resource_ids=(OTHER,))) as remote,
    ):
        await remote.discover()
        await remote.search("One") if tools else await remote.list_resources()
        before = len(state["calls"])
        with pytest.raises(source.MCPSourceError, match="denied"):
            await remote.read(IDENTITY)
        assert len(state["calls"]) == before


@pytest.mark.asyncio
async def test_partial_listing_and_cursor_replay_never_claim_completion(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async with synthetic_server(monkeypatch) as state, client() as remote:
        state["next"] = "next-page"
        first = await remote.list_resources()
        assert not first.complete
        state["next"] = None
        last = await remote.list_resources(first.next_cursor)
        assert last.complete
        before = len(state["requests"])
        with pytest.raises(source.MCPSourceError, match="denied"):
            await remote.list_resources(first.next_cursor)
        assert len(state["requests"]) == before


@pytest.mark.asyncio
async def test_page_limit_prevents_another_remote_request(monkeypatch: pytest.MonkeyPatch) -> None:
    limits = source.MCPLimits(max_pages=1)
    async with synthetic_server(monkeypatch) as state, client(config(limits=limits)) as remote:
        state["next"] = "next-page"
        first = await remote.list_resources()
        before = len(state["requests"])
        with pytest.raises(source.MCPSourceError, match="limit"):
            await remote.list_resources(first.next_cursor)
        assert len(state["requests"]) == before


@pytest.mark.asyncio
@pytest.mark.parametrize("tools", [False, True])
async def test_returned_identity_cannot_replace_selected_identity(
    monkeypatch: pytest.MonkeyPatch, tools: bool
) -> None:
    async with (
        synthetic_server(monkeypatch, tools=tools) as state,
        client(config(tools=tools, approved_resource_ids=(IDENTITY,))) as remote,
    ):
        state["return_uri"], state["return_id"] = OTHER, OTHER
        with pytest.raises(source.MCPSourceError):
            await remote.read(IDENTITY)


@pytest.mark.asyncio
async def test_content_limit_is_enforced_without_truncating_evidence(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    limits = source.MCPLimits(max_content_bytes=4)
    async with (
        synthetic_server(monkeypatch),
        client(config(limits=limits, approved_resource_ids=(IDENTITY,))) as remote,
    ):
        with pytest.raises(source.MCPSourceError, match="limit"):
            await remote.read(IDENTITY)


@pytest.mark.asyncio
async def test_client_leaves_the_callers_query_tag(monkeypatch: pytest.MonkeyPatch) -> None:
    with query_tag("caller"):
        async with (
            synthetic_server(monkeypatch),
            client(config(approved_resource_ids=(IDENTITY,))) as remote,
        ):
            await remote.read(IDENTITY)
            assert current_query_tag() == "caller"
        assert current_query_tag() == "caller"


@pytest.mark.asyncio
async def test_revocation_prevents_the_next_read(monkeypatch: pytest.MonkeyPatch) -> None:
    allowed = True

    async def recheck() -> None:
        if not allowed:
            raise source.MCPSourceError("denied")

    async with synthetic_server(monkeypatch) as state:
        async with source.MCPSourceClient(
            config(), source.MCPBearer(SECRET, ENDPOINT), validate_access=recheck
        ) as remote:
            await remote.list_resources()
            allowed = False
            before = len(state["requests"])
            with pytest.raises(source.MCPSourceError, match="denied"):
                await remote.read(IDENTITY)
            assert len(state["requests"]) == before


@pytest.mark.asyncio
async def test_cancellation_closes_the_sdk_request(monkeypatch: pytest.MonkeyPatch) -> None:
    async with synthetic_server(monkeypatch) as state:
        state["hang"] = True

        async def read() -> None:
            async with client(config(approved_resource_ids=(IDENTITY,))) as remote:
                await remote.read(IDENTITY)

        task = asyncio.create_task(read())
        await asyncio.wait_for(state["read_entered"].wait(), timeout=2)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        await asyncio.wait_for(state["read_cancelled"].wait(), timeout=2)


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [301, 302, 307, 308, 401, 403])
async def test_transport_refuses_redirects_and_auth_challenges(
    monkeypatch: pytest.MonkeyPatch, status: int
) -> None:
    calls = []

    async def reply(request: httpx.Request) -> httpx.Response:
        calls.append(str(request.url))
        return httpx.Response(status, headers={"location": "https://source.example/other"})

    monkeypatch.setattr(source.httpx, "AsyncHTTPTransport", lambda **kw: httpx.MockTransport(reply))

    async def pinned(*args: Any, **kw: Any) -> tuple[str, str, str, str]:
        return "", "https://93.184.216.34/mcp", "source.example", "source.example"

    monkeypatch.setattr(source, "pinned_target", pinned)
    transport = source._PinnedTransport(
        config(), source.MCPBearer(SECRET, ENDPOINT), asyncio.get_running_loop().time() + 2, access
    )
    async with httpx.AsyncClient(transport=transport) as http:
        with pytest.raises(source.MCPSourceError, match="denied"):
            await http.post(ENDPOINT)
    assert calls == ["https://93.184.216.34/mcp"]


@pytest.mark.asyncio
async def test_private_dns_refusal_sends_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = []

    async def reply(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return httpx.Response(200)

    async def refused(*args: Any, **kw: Any) -> tuple[str, str, str, str]:
        return "private host", "", "", ""

    monkeypatch.setattr(source.httpx, "AsyncHTTPTransport", lambda **kw: httpx.MockTransport(reply))
    monkeypatch.setattr(source, "pinned_target", refused)
    transport = source._PinnedTransport(
        config(), source.MCPBearer(SECRET, ENDPOINT), asyncio.get_running_loop().time() + 2, access
    )
    async with httpx.AsyncClient(transport=transport) as http:
        with pytest.raises(source.MCPSourceError, match="denied"):
            await http.get(ENDPOINT)
    assert calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize("tools", [False, True])
async def test_list_and_search_cannot_grant_read_authority(
    monkeypatch: pytest.MonkeyPatch, tools: bool
) -> None:
    async with (
        synthetic_server(monkeypatch, tools=tools) as state,
        client(config(tools=tools)) as remote,
    ):
        await remote.search("One") if tools else await remote.list_resources()
        before = len(state["calls"])
        with pytest.raises(source.MCPSourceError, match="denied"):
            await remote.read(IDENTITY)
        assert len(state["calls"]) == before


def test_largest_selection_has_a_receipt_fingerprint() -> None:
    limits = source.MCPLimits(max_results=1000)
    ids = tuple(f"doc://workspace/{index:04}/" + "x" * 2000 for index in range(1000))
    assert len(client(config(approved_resource_ids=ids, limits=limits)).config_sha256) == 64


@pytest.mark.asyncio
async def test_configuration_and_schema_snapshots_cannot_be_mutated_by_the_caller(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    conf = config(tools=True, approved_resource_ids=(IDENTITY,))
    remote = client(conf)
    fingerprint = remote.config_sha256
    assert conf.read is not None
    conf.read.input_schema["properties"]["extra"] = dict(STRING)
    snapshot = remote.config
    assert snapshot.read is not None
    snapshot.read.fixed_arguments["workspace"] = "changed"
    async with synthetic_server(monkeypatch, tools=True) as state, remote:
        assert remote.config_sha256 == fingerprint
        document = await remote.read(IDENTITY)
        assert document.receipt is not None
        assert document.receipt.config_sha256 == fingerprint
        assert state["calls"][-1][1]["workspace"] == "fixed"


@pytest.mark.asyncio
async def test_text_resource_media_type_is_preserved(monkeypatch: pytest.MonkeyPatch) -> None:
    async with (
        synthetic_server(monkeypatch) as state,
        client(config(approved_resource_ids=(IDENTITY,))) as remote,
    ):
        state["mime_type"] = "text/markdown"
        document = await remote.read(IDENTITY)
        assert document.mime_type == "text/markdown"


@pytest.mark.asyncio
async def test_deadline_preserves_timeout_category_and_cancels(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    conf = config(approved_resource_ids=(IDENTITY,), limits=source.MCPLimits(timeout_seconds=2))
    async with synthetic_server(monkeypatch) as state:
        state["hang"] = True
        async with client(conf) as remote:
            with pytest.raises(source.MCPSourceError) as error:
                await remote.read(IDENTITY)
            assert error.value.code == "timeout"
        # The deadline also cancels the server's hung read, not just the caller's wait.
        await asyncio.wait_for(state["read_cancelled"].wait(), timeout=2)


@pytest.mark.asyncio
async def test_wire_budget_preserves_limit_category(monkeypatch: pytest.MonkeyPatch) -> None:
    conf = config(limits=source.MCPLimits(max_wire_bytes=32))
    async with synthetic_server(monkeypatch):
        with pytest.raises(source.MCPSourceError) as error:
            async with client(conf):
                pass
        assert error.value.code == "limit"


@pytest.mark.asyncio
async def test_upstream_metadata_and_content_never_reach_diagnostics(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    import logging

    from opentelemetry import context
    from opentelemetry.context import _SUPPRESS_INSTRUMENTATION_KEY

    from server.core.diagnostics import codes_only

    caplog.set_level(logging.DEBUG)
    async with (
        synthetic_server(monkeypatch),
        client(config(approved_resource_ids=(IDENTITY,))) as remote,
    ):
        assert codes_only()
        assert context.get_value(_SUPPRESS_INSTRUMENTATION_KEY)
        await remote.list_resources()
        await remote.read(IDENTITY)
        logging.getLogger("mcp.client.streamable_http").error("%s %s %s", SECRET, TEXT, ENDPOINT)
    assert SECRET not in caplog.text
    assert TEXT not in caplog.text
    assert ENDPOINT not in caplog.text


def test_nested_sdk_error_groups_keep_only_fixed_categories() -> None:
    error = ExceptionGroup(
        "private error",
        [ValueError(SECRET), ExceptionGroup(TEXT, [source.MCPSourceError("denied")])],
    )
    assert source._error_code(error) == "denied"


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [401, 403])
async def test_sdk_initial_auth_refusal_preserves_denied_and_closes(
    monkeypatch: pytest.MonkeyPatch, status: int
) -> None:
    async with synthetic_server(monkeypatch) as state:
        state["unauthorized"] = status
        with pytest.raises(source.MCPSourceError, match="denied"):
            async with client():
                pytest.fail("a refused credential opened a session")
        assert state["calls"] == []


@pytest.mark.asyncio
async def test_sdk_upstream_revocation_leaves_no_extra_cleanup_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async with (
        synthetic_server(monkeypatch) as state,
        client(config(approved_resource_ids=(IDENTITY,))) as remote,
    ):
        await remote.read(IDENTITY)
        state["unauthorized"] = 403
        before = len(state["calls"])
        with pytest.raises(source.MCPSourceError, match="denied"):
            await remote.read(IDENTITY)
        assert len(state["calls"]) == before


@pytest.mark.asyncio
async def test_mapped_citation_can_differ_from_identity_without_becoming_an_endpoint(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async with (
        synthetic_server(monkeypatch, tools=True) as state,
        client(config(tools=True, approved_resource_ids=(IDENTITY,))) as remote,
    ):
        state["citation"] = "https://citation.example/document/one"
        document = await remote.read(IDENTITY)
        assert document.resource_id == IDENTITY
        assert document.uri == state["citation"]
        assert document.receipt is not None
        assert document.receipt.requested_id == IDENTITY
        assert all(request["url"] == "https://93.184.216.34/mcp" for request in state["requests"])


@pytest.mark.asyncio
@pytest.mark.parametrize("binary", [False, True])
async def test_binary_or_mixed_media_resources_cannot_masquerade_as_text(
    monkeypatch: pytest.MonkeyPatch, binary: bool
) -> None:
    async with (
        synthetic_server(monkeypatch) as state,
        client(config(approved_resource_ids=(IDENTITY,))) as remote,
    ):
        state["contents"] = (
            [types.BlobResourceContents(uri=IDENTITY, blob="YmluYXJ5")]
            if binary
            else [
                types.TextResourceContents(uri=IDENTITY, text="one", mimeType="text/plain"),
                types.TextResourceContents(uri=IDENTITY, text="two", mimeType="text/markdown"),
            ]
        )
        with pytest.raises(source.MCPSourceError, match="unsupported"):
            await remote.read(IDENTITY)


@pytest.mark.asyncio
async def test_resource_joining_separator_counts_towards_content_budget(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    conf = config(approved_resource_ids=(IDENTITY,), limits=source.MCPLimits(max_content_bytes=4))
    async with synthetic_server(monkeypatch) as state, client(conf) as remote:
        state["contents"] = [
            types.TextResourceContents(uri=IDENTITY, text="aa"),
            types.TextResourceContents(uri=IDENTITY, text="bb"),
        ]
        with pytest.raises(source.MCPSourceError, match="limit"):
            await remote.read(IDENTITY)


@pytest.mark.asyncio
async def test_existing_pin_helper_is_used_once_and_transport_strips_foreign_headers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.core import webhooks

    resolutions = []
    requests = []

    async def resolve(host: str, **kw: Any) -> tuple[str, str]:
        resolutions.append((host, kw))
        return "", "93.184.216.34"

    async def reply(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(200, text="synthetic", headers={"content-type": "text/event-stream"})

    monkeypatch.setattr(webhooks, "vet_host", resolve)
    transport = source._PinnedTransport(
        config(),
        source.MCPBearer(SECRET, ENDPOINT),
        asyncio.get_running_loop().time() + 5,
        access,
        transport=httpx.MockTransport(reply),
    )
    async with httpx.AsyncClient(transport=transport) as http:
        for _ in range(2):
            await http.get(
                ENDPOINT,
                headers={
                    "authorization": "Bearer inbound-loom-token",
                    "cookie": "foreign",
                    "x-loom-org": "foreign",
                    "traceparent": "foreign",
                },
            )
    assert resolutions == [("source.example", {"allow_private": False, "name_address": False})]
    assert len(requests) == 2
    for request in requests:
        assert str(request.url) == "https://93.184.216.34/mcp"
        assert request.extensions["sni_hostname"] == "source.example"
        assert request.headers["host"] == "source.example"
        assert request.headers["authorization"] == "Bearer " + SECRET
        assert all(name not in request.headers for name in ("cookie", "x-loom-org", "traceparent"))


@pytest.mark.parametrize(
    "node",
    [
        {"type": "string", "maxLength": 10, "items": {"$ref": "urn:synthetic:hidden"}},
        {"type": "object", "additionalProperties": False, "items": {"$ref": "urn:hidden"}},
        {"type": "number", "properties": {"text": {"$ref": "urn:hidden"}}},
        {"type": "boolean", "additionalProperties": {"$ref": "urn:hidden"}},
        {
            "type": "null",
            "items": {
                "type": "array",
                "maxItems": 1,
                "items": {"$ref": "https://reference.example/hidden"},
            },
        },
        {
            "type": "array",
            "maxItems": 1,
            "items": STRING,
            "properties": {"hidden": {"$ref": "urn:hidden"}},
        },
        {"type": "string", "maxLength": 10, "minimum": 0},
        {"type": "integer", "required": ["hidden"]},
    ],
)
def test_schema_hardening_rejects_type_inapplicable_keywords(node: dict[str, Any]) -> None:
    read = mapping("fetch")
    read.output_schema["properties"]["text"] = node
    with pytest.raises(source.MCPSourceError, match="^MCP source config$"):
        client(source.MCPSourceConfig(ENDPOINT, ENDPOINT, approved_tools=("fetch",), read=read))


@pytest.mark.parametrize("keyword", ["$ref", "$dynamicRef"])
@pytest.mark.parametrize(
    "uri",
    ["urn:synthetic:no-retrieval", "https://reference.example/schema", "file:///synthetic/schema"],
)
def test_schema_hardening_runtime_never_retrieves_external_resources(
    monkeypatch: pytest.MonkeyPatch, keyword: str, uri: str
) -> None:
    attempted: list[str] = []

    def intercepted(request: Any) -> io.BytesIO:
        attempted.append(request.full_url)
        return io.BytesIO(b'{"type":"string"}')

    monkeypatch.setattr(urllib.request, "urlopen", intercepted)
    # Deliberately bypass admission: a future admission defect must still be safe.
    schema = {keyword: uri, "type": "string", "maxLength": 10}
    with pytest.raises(source.MCPSourceError, match="schema"):
        source._validate(schema, "body", 1024)
    assert attempted == [], "validation escaped the pinned HTTP boundary"


def test_schema_hardening_retains_supported_subset_validation() -> None:
    schema = {
        "type": "object",
        "additionalProperties": False,
        "properties": {
            "rows": {
                "type": "array",
                "maxItems": 2,
                "minItems": 1,
                "items": {"type": "string", "maxLength": 10, "minLength": 1},
            },
            "count": {"type": "integer", "minimum": 1, "maximum": 2},
            "weight": {"type": "number", "minimum": 0, "maximum": 1},
            "present": {"type": "boolean", "const": True},
            "absent": {"type": "null"},
        },
        "required": ["rows", "count"],
    }
    source._schema(schema)
    source._validate(
        schema, {"rows": ["one"], "count": 1, "weight": 0.5, "present": True, "absent": None}, 1024
    )
    for invalid in ({"rows": [], "count": 1}, {"rows": ["one"], "count": 3}):
        with pytest.raises(source.MCPSourceError, match="schema"):
            source._validate(schema, invalid, 1024)


def test_schemas_without_optional_bounds_and_with_a_dialect_are_accepted() -> None:
    # The shape the TypeScript SDK emits: a dialect, no size bounds, optional fields.
    schema = {
        "$schema": "http://json-schema.org/draft-07/schema#",
        "type": "object",
        "properties": {
            "id": {"type": "string"},
            "tags": {"type": "array", "items": {"type": "string"}},
            "limit": {"type": "integer", "default": 10},
        },
        "required": ["id"],
        "additionalProperties": False,
    }
    source._schema(schema)
    source._validate(schema, {"id": "a", "tags": ["b"]}, 1024)
    with pytest.raises(source.MCPSourceError, match="limit"):
        source._validate(schema, {"id": "a" * 2000}, 1024)


@pytest.mark.parametrize(
    "schema",
    [
        {"$schema": "https://elsewhere.example/schema", "type": "string"},
        {"type": "object", "additionalProperties": {"type": "string"}},
        {"type": "object", "properties": {"a": {"$ref": "#/$defs/a"}}, "$defs": {}},
        {"anyOf": [{"type": "string"}, {"type": "null"}]},
    ],
    ids=["unknown-dialect", "schema-additional", "local-ref", "any-of"],
)
def test_schemas_outside_the_subset_are_still_refused(schema: dict[str, Any]) -> None:
    with pytest.raises(source.MCPSourceError, match="schema"):
        source._schema(schema)


def test_tool_mapping_refusals_at_construction_are_config_errors() -> None:
    read = replace(mapping("fetch"), name="")
    with pytest.raises(source.MCPSourceError, match="^MCP source config$"):
        client(source.MCPSourceConfig(ENDPOINT, ENDPOINT, approved_tools=("",), read=read))


def test_listing_skips_uris_the_sdk_would_respell() -> None:
    raw = {
        "resources": [
            {"uri": IDENTITY, "name": "One"},
            {"uri": "HTTPS://Docs.example/a", "name": "Respelled"},
            {"uri": "https://user:secret@docs.example/b", "name": "Credentialed"},
        ],
        "skipped_resources": 0,
    }
    result = source._ListResourcesResult.model_validate(raw)
    assert [str(row.uri) for row in result.resources] == [IDENTITY]
    assert result.skipped_resources == 2


def paginated_config() -> source.MCPSourceConfig:
    conf = config(tools=True)
    assert conf.search is not None
    search = replace(conf.search, cursor_argument="cursor", next_cursor_path=("cursor",))
    return replace(conf, search=search)


@pytest.mark.parametrize("cursor_argument", [None, "undeclared", "numeric"])
def test_search_mapping_requires_a_string_cursor_argument(cursor_argument: str | None) -> None:
    conf = paginated_config()
    assert conf.search is not None
    search = replace(conf.search, cursor_argument=cursor_argument)
    search.input_schema["properties"]["numeric"] = {"type": "integer"}
    with pytest.raises(source.MCPSourceError, match="^MCP source config$"):
        client(replace(conf, search=search))


def test_search_mapping_refuses_a_cursor_argument_without_a_cursor_path() -> None:
    conf = paginated_config()
    assert conf.search is not None
    with pytest.raises(source.MCPSourceError, match="^MCP source config$"):
        client(replace(conf, search=replace(conf.search, next_cursor_path=None)))


@pytest.mark.parametrize(
    "fixed",
    [
        {"workspace": "fixed", "undeclared": "x"},
        {"workspace": "other"},
        {},
    ],
    ids=["undeclared", "invalid", "required-missing"],
)
def test_tool_mapping_checks_fixed_arguments_at_construction(fixed: dict[str, Any]) -> None:
    conf = config(tools=True)
    assert conf.read is not None
    with pytest.raises(source.MCPSourceError, match="^MCP source config$"):
        client(replace(conf, read=replace(conf.read, fixed_arguments=fixed)))


@pytest.mark.parametrize(
    "identity", ["https://docs.example:443/a", "https://user:secret@docs.example/a", "not a uri"]
)
def test_resource_selection_must_keep_its_uri_spelling(identity: str) -> None:
    with pytest.raises(source.MCPSourceError, match="^MCP source config$"):
        client(config(approved_resource_ids=(identity,)))


def test_limits_count_utf8_bytes_not_escapes() -> None:
    text = "日本語"
    source._json(text, len(json.dumps(text, ensure_ascii=False).encode()))
    with pytest.raises(source.MCPSourceError, match="limit"):
        source._json(text, len(json.dumps(text, ensure_ascii=False).encode()) - 1)


@pytest.mark.asyncio
async def test_mapped_output_is_validated_off_the_event_loop(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    validate = source._validate
    threads: list[bool] = []

    def recording(schema: dict[str, Any], value: Any, maximum: int) -> None:
        threads.append(threading.current_thread() is threading.main_thread())
        validate(schema, value, maximum)

    async def refuse(*args: Any) -> None:
        raise AssertionError("the SDK validated the output on the event loop")

    monkeypatch.setattr(source, "_validate", recording)
    monkeypatch.setattr(ClientSession, "_validate_tool_result", refuse)
    conf = config(tools=True, approved_resource_ids=(IDENTITY,))
    async with synthetic_server(monkeypatch, tools=True), client(conf) as remote:
        await remote.read(IDENTITY)
    # Configuration and input checks run on the loop; only the output check does not.
    assert threads[-1] is False and threads.count(False) == 1


def test_a_lone_surrogate_in_the_configuration_is_a_config_error() -> None:
    with pytest.raises(source.MCPSourceError, match="^MCP source config$"):
        client(config(approved_resource_ids=("doc://workspace/\ud800",)))


def test_mapped_text_that_is_not_a_string_is_a_schema_error() -> None:
    conf = config(tools=True)
    assert conf.read is not None
    value = {"id": IDENTITY, "title": "t", "text": 5, "uri": IDENTITY}
    with pytest.raises(source.MCPSourceError, match="schema"):
        client(conf)._evidence(value, conf.read)


def test_search_mapping_refuses_a_required_cursor_argument() -> None:
    conf = paginated_config()
    assert conf.search is not None
    conf.search.input_schema["required"].append("cursor")
    with pytest.raises(source.MCPSourceError, match="^MCP source config$"):
        client(conf)


@pytest.mark.parametrize(
    "cursor", [{"cursor_argument": "cursor"}, {"next_cursor_path": ("cursor",)}]
)
def test_read_mapping_refuses_pagination(cursor: dict[str, Any]) -> None:
    conf = config(tools=True)
    assert conf.read is not None
    with pytest.raises(source.MCPSourceError, match="^MCP source config$"):
        client(replace(conf, read=replace(conf.read, **cursor)))


@pytest.mark.parametrize("argument_name", ["undeclared", "numeric"])
def test_tool_mapping_requires_a_string_argument(argument_name: str) -> None:
    conf = config(tools=True)
    assert conf.read is not None
    read = replace(conf.read, argument_name=argument_name)
    read.input_schema["properties"]["numeric"] = {"type": "integer"}
    with pytest.raises(source.MCPSourceError, match="^MCP source config$"):
        client(replace(conf, read=read))


@pytest.mark.asyncio
async def test_state_guard_mapped_search_accepts_final_optional_cursor_omission(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async with (
        synthetic_server(monkeypatch, tools=True) as state,
        client(paginated_config()) as remote,
    ):
        state["paginate"] = True
        first = await remote.search("alpha")
        assert first.next_cursor == "page-2" and not first.complete
        final = await remote.search("alpha", first.next_cursor)
        assert final.next_cursor is None and final.complete
        assert len(final.items) == 1
        assert all(item.receipt is None for item in final.items)


@pytest.mark.asyncio
async def test_state_guard_same_cursor_text_is_independent_across_scopes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async with (
        synthetic_server(monkeypatch, tools=True, both=True) as state,
        client(paginated_config()) as remote,
    ):
        state["paginate"], state["next"] = True, "page-2"
        alpha = await remote.search("alpha")
        beta = await remote.search("beta")
        resources = await remote.list_resources()
        assert alpha.next_cursor == beta.next_cursor == resources.next_cursor == "page-2"
        assert (await remote.search("alpha", alpha.next_cursor)).complete
        assert (await remote.search("beta", beta.next_cursor)).complete
        state["next"] = None
        assert (await remote.list_resources(resources.next_cursor)).complete


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["replay", "cross-scope"])
async def test_state_guard_scoped_cursor_still_refuses_replay_or_unissued_scope(
    monkeypatch: pytest.MonkeyPatch, mode: str
) -> None:
    async with (
        synthetic_server(monkeypatch, tools=True) as state,
        client(paginated_config()) as remote,
    ):
        state["paginate"] = True
        first = await remote.search("alpha")
        if mode == "replay":
            assert (await remote.search("alpha", first.next_cursor)).complete
        query = "beta" if mode == "cross-scope" else "alpha"
        with pytest.raises(source.MCPSourceError, match="denied"):
            await remote.search(query, first.next_cursor)


@pytest.mark.asyncio
async def test_a_restarted_search_may_receive_the_same_cursor(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async with (
        synthetic_server(monkeypatch, tools=True) as state,
        client(paginated_config()) as remote,
    ):
        state["paginate"] = True
        first = await remote.search("alpha")
        again = await remote.search("alpha")
        assert again.next_cursor == first.next_cursor
        # The cursor continues the run that issued it last, once.
        assert (await remote.search("alpha", again.next_cursor)).complete
        with pytest.raises(source.MCPSourceError, match="denied"):
            await remote.search("alpha", first.next_cursor)


@pytest.mark.asyncio
@pytest.mark.parametrize("cursor", ["", None, 17])
async def test_state_guard_present_invalid_cursor_is_never_completion(
    monkeypatch: pytest.MonkeyPatch, cursor: Any
) -> None:
    async with (
        synthetic_server(monkeypatch, tools=True) as state,
        client(paginated_config()) as remote,
    ):
        state["paginate"], state["page_cursor"] = True, cursor
        with pytest.raises(source.MCPSourceError, match="^MCP source schema$"):
            await remote.search("alpha")


@pytest.mark.asyncio
@pytest.mark.parametrize("code", ["denied", "limit", "protocol"])
async def test_state_guard_search_cannot_publish_after_terminal_failure(
    monkeypatch: pytest.MonkeyPatch, code: source.ErrorCode
) -> None:
    task: asyncio.Task[source.MCPPage] | None = None

    async def authority() -> None:
        if asyncio.current_task() is task and state["calls"]:
            assert remote._transport is not None
            remote._transport.failure = code

    async with synthetic_server(monkeypatch, tools=True) as state:
        async with source.MCPSourceClient(
            config(tools=True), source.MCPBearer(SECRET, ENDPOINT), validate_access=authority
        ) as remote:
            task = asyncio.create_task(remote.search("alpha"))
            with pytest.raises(source.MCPSourceError, match=code):
                await task
            assert state["calls"][-1][0] == "find"
            before = len(state["requests"])
            with pytest.raises(source.MCPSourceError, match=code):
                await remote.search("beta")
            assert len(state["requests"]) == before


@pytest.mark.asyncio
@pytest.mark.parametrize("present", [False, True])
async def test_a_null_cursor_is_refused_and_an_omitted_one_ends_the_listing(
    monkeypatch: pytest.MonkeyPatch, present: bool
) -> None:
    conf = paginated_config()
    assert conf.search is not None
    # An open schema that leaves the cursor undescribed lets a null reach the client's
    # own cursor check.
    output = conf.search.output_schema
    del output["properties"]["cursor"]
    output["additionalProperties"] = True
    async with synthetic_server(monkeypatch, tools=True) as state, client(conf) as remote:
        state["search_output_schema"] = output
        state["paginate"], state["page_cursor"] = present, None
        if present:
            with pytest.raises(source.MCPSourceError, match="schema"):
                await remote.search("alpha")
            assert state["calls"][-1][0] == "find"
            assert remote._owner_task is not None and remote._owner_task.done()
            requests = len(state["requests"])
            with pytest.raises(source.MCPSourceError, match="schema"):
                await remote.search("beta")
            assert len(state["requests"]) == requests
        else:
            final = await remote.search("alpha")
            assert final.complete and final.next_cursor is None
            assert all(item.receipt is None for item in final.items)


@pytest.mark.parametrize(
    "schema",
    [
        {"type": "boolean"},
        {"type": "integer"},
        {"type": "null"},
        {"type": "array", "maxItems": 1, "items": STRING},
        {"type": "object", "additionalProperties": False},
    ],
)
def test_a_cursor_the_schema_pins_to_a_non_string_is_refused_at_setup(
    schema: dict[str, Any],
) -> None:
    conf = paginated_config()
    assert conf.search is not None
    conf.search.output_schema["properties"]["cursor"] = schema
    with pytest.raises(source.MCPSourceError, match="^MCP source config$"):
        client(conf)


@pytest.mark.parametrize("schema", [{"type": "null"}, {"type": "integer"}])
def test_a_cursor_under_a_non_object_parent_is_refused_at_setup(
    schema: dict[str, Any],
) -> None:
    conf = paginated_config()
    assert conf.search is not None
    output = copy.deepcopy(conf.search.output_schema)
    output["properties"]["page"] = schema
    conf = replace(
        conf, search=replace(conf.search, output_schema=output, next_cursor_path=("page", "cursor"))
    )
    with pytest.raises(source.MCPSourceError, match="^MCP source config$"):
        client(conf)


@pytest.mark.parametrize(
    "selector,schema",
    [
        ("id", {"type": "integer"}),
        ("uri", {"type": "null"}),
    ],
)
def test_a_selector_the_schema_pins_to_a_non_string_is_refused_at_setup(
    selector: str, schema: dict[str, Any]
) -> None:
    conf = paginated_config()
    assert conf.search is not None
    rows = conf.search.output_schema["properties"][conf.search.items_path[-1]]
    rows["items"].setdefault("properties", {})[selector] = schema
    with pytest.raises(source.MCPSourceError, match="^MCP source config$"):
        client(conf)


@pytest.mark.asyncio
async def test_status_cursor_schema_admitted_string_still_has_normalized_bound(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    conf = paginated_config()
    assert conf.search is not None
    conf.search.output_schema["properties"]["cursor"] = {"type": "string", "maxLength": 4096}
    async with synthetic_server(monkeypatch, tools=True) as state, client(conf) as remote:
        state["search_output_schema"] = conf.search.output_schema
        state["paginate"], state["page_cursor"] = True, "x" * 2049
        with pytest.raises(source.MCPSourceError, match="limit"):
            await remote.search("alpha")
        assert state["calls"][-1][0] == "find"


@pytest.mark.parametrize(
    "endpoint,audience",
    [
        ("https://faß.example/mcp", "https://fass.example/mcp"),
        ("https://fass.example/mcp", "https://faß.example/mcp"),
        ("https://ς.example/mcp", "https://σ.example/mcp"),
        ("https://σ.example/mcp", "https://ς.example/mcp"),
        ("https://xn--fa-hia.example/mcp", "https://fass.example/mcp"),
        ("https://source.example/mcp", "https://other.example/mcp"),
        ("https://source.example./mcp", "https://source.example/mcp"),
        ("https://source.example/mcp", "https://source.example./mcp"),
        ("https://source.example:444/mcp", "https://source.example:443/mcp"),
        ("https://[2001:db8::1]/mcp", "https://[2001:db8::2]/mcp"),
        ("https://[2001:0db8:0:0::1]/mcp", "https://[2001:db8::1]/mcp"),
    ],
)
@pytest.mark.asyncio
async def test_origin_wire_distinct_hosts_refuse_before_pin_or_dispatch(
    monkeypatch: pytest.MonkeyPatch, endpoint: str, audience: str
) -> None:
    calls = []

    async def pin(*args: Any, **kw: Any) -> tuple[str, str, str, str]:
        calls.append("pin")
        raise AssertionError("invalid binding reached DNS pin")

    async def reply(request: httpx.Request) -> httpx.Response:
        calls.append("http")
        raise AssertionError("invalid binding reached HTTP")

    monkeypatch.setattr(source, "pinned_target", pin)
    async with httpx.MockTransport(reply) as transport:
        with pytest.raises(source.MCPSourceError, match="^MCP source config$") as refused:
            source.MCPSourceClient(
                source.MCPSourceConfig(endpoint, audience),
                source.MCPBearer(SECRET, audience),
                validate_access=access,
                _transport=transport,
            )
    assert SECRET not in str(refused.value)
    assert calls == []


@pytest.mark.parametrize(
    "endpoint,audience,ascii_host,host_header",
    [
        (ENDPOINT, ENDPOINT, "source.example", "source.example"),
        ("https://SOURCE.EXAMPLE:443/mcp", ENDPOINT, "source.example", "source.example"),
        (
            "https://faß.example/mcp",
            "https://xn--fa-hia.example/mcp",
            "xn--fa-hia.example",
            "xn--fa-hia.example",
        ),
        (
            "https://XN--FA-HIA.EXAMPLE/mcp",
            "https://faß.example/mcp",
            "xn--fa-hia.example",
            "xn--fa-hia.example",
        ),
        (
            "https://ς.example/mcp",
            "https://xn--3xa.example/mcp",
            "xn--3xa.example",
            "xn--3xa.example",
        ),
        (
            "https://σ.example/mcp",
            "https://XN--4XA.EXAMPLE/mcp",
            "xn--4xa.example",
            "xn--4xa.example",
        ),
        (
            "https://BÜCHER.example/mcp",
            "https://xn--bcher-kva.example/mcp",
            "xn--bcher-kva.example",
            "xn--bcher-kva.example",
        ),
        (
            "https://source.example:8443/mcp",
            "https://SOURCE.EXAMPLE:8443/profile",
            "source.example",
            "source.example:8443",
        ),
        (
            "https://[2001:db8::1]:443/mcp",
            "https://[2001:db8::1]/mcp",
            "2001:db8::1",
            "[2001:db8::1]",
        ),
    ],
)
@pytest.mark.asyncio
async def test_origin_canonical_binding_matches_pin_and_actual_dispatch(
    monkeypatch: pytest.MonkeyPatch,
    endpoint: str,
    audience: str,
    ascii_host: str,
    host_header: str,
) -> None:
    from server.core import webhooks

    pins = []
    resolutions = []
    requests = []
    existing_pin = source.pinned_target

    async def resolve(host: str, **kw: Any) -> tuple[str, str]:
        resolutions.append((host, kw))
        return "", "93.184.216.34"

    async def pin(url: str, **kw: Any) -> tuple[str, str, str, str]:
        pins.append(url)
        assert httpx.URL(url).raw_host == ascii_host.encode("ascii")
        assert url.isascii()
        return await existing_pin(url, **kw)

    async def reply(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        assert pins and resolutions
        assert request.headers["host"] == host_header
        assert request.extensions["sni_hostname"] == ascii_host
        assert request.headers["authorization"] == "Bearer " + SECRET
        assert request.url.raw_host == b"93.184.216.34"
        return httpx.Response(
            200, headers={"content-type": "text/event-stream"}, content=b": ok\n\n"
        )

    monkeypatch.setattr(webhooks, "vet_host", resolve)
    monkeypatch.setattr(source, "pinned_target", pin)
    conf = source.MCPSourceConfig(endpoint, audience)
    credential = source.MCPBearer(SECRET, audience)
    admitted = source.MCPSourceClient(conf, credential, validate_access=access)
    assert source._origin(endpoint) == ("https", ascii_host, httpx.URL(endpoint).port or 443)
    transport = source._PinnedTransport(
        admitted.config,
        admitted.credential,
        asyncio.get_running_loop().time() + 5,
        access,
        transport=httpx.MockTransport(reply),
    )
    async with httpx.AsyncClient(transport=transport, trust_env=False) as http:
        response = await http.get(endpoint)
        assert response.content == b": ok\n\n"
    assert pins == [str(httpx.URL(endpoint))]
    assert resolutions == [(ascii_host, {"allow_private": False, "name_address": False})]
    assert len(requests) == 1
    assert admitted.config.endpoint == endpoint
    assert admitted.config.bearer_audience == audience


@pytest.mark.parametrize(
    "endpoint",
    [
        "https://\ud800.example/mcp",
        "https://☃.example/mcp",
        "https://[broken]/mcp",
        "https://source.example:bad/mcp",
        "https://source.example:65536/mcp",
        "https://source.example:0/mcp",
        "https://@source.example/mcp",
        "https://source.example/mcp?private",
        "https://source.example/mcp#private",
        "https://source.example/./mcp",
        "https://source.example/%2e/mcp",
        "https://source.example/white space",
        "https://source.example/\tprivate",
        "https://source.example/\x7fprivate",
    ],
)
def test_origin_bad_urls_have_only_fixed_private_failures(endpoint: str) -> None:
    with pytest.raises(source.MCPSourceError) as refused:
        source.MCPSourceClient(
            source.MCPSourceConfig(endpoint, endpoint),
            source.MCPBearer(SECRET, endpoint),
            validate_access=access,
        )
    assert str(refused.value) in {"MCP source " + code for code in ("config", "schema", "limit")}
    assert SECRET not in str(refused.value)


@pytest.mark.parametrize(
    "endpoint,pinned_host,pinned_sni",
    [
        (ENDPOINT, "other.example", "source.example"),
        (ENDPOINT, "source.example", "other.example"),
        (ENDPOINT, "source.example:444", "source.example"),
        ("https://source.example./mcp", "source.example", "source.example"),
    ],
)
@pytest.mark.asyncio
async def test_origin_pin_alias_refuses_before_credential_dispatch(
    monkeypatch: pytest.MonkeyPatch, endpoint: str, pinned_host: str, pinned_sni: str
) -> None:
    requests = []
    pins = []

    async def pin(url: str, **kw: Any) -> tuple[str, str, str, str]:
        pins.append(url)
        return "", "https://93.184.216.34/mcp", pinned_host, pinned_sni

    async def reply(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(200, headers={"content-type": "text/event-stream"})

    monkeypatch.setattr(source, "pinned_target", pin)
    conf = source.MCPSourceConfig(endpoint, endpoint)
    credential = source.MCPBearer(SECRET, endpoint)
    admitted = source.MCPSourceClient(conf, credential, validate_access=access)
    assert source._origin(endpoint)[1] == httpx.URL(endpoint).raw_host.decode("ascii")
    transport = source._PinnedTransport(
        admitted.config,
        admitted.credential,
        asyncio.get_running_loop().time() + 5,
        access,
        transport=httpx.MockTransport(reply),
    )
    async with httpx.AsyncClient(transport=transport, trust_env=False) as http:
        with pytest.raises(source.MCPSourceError, match="^MCP source denied$"):
            await http.get(endpoint)
    assert pins == [str(httpx.URL(endpoint))]
    assert requests == []
    assert transport.failure == "denied"


@pytest.mark.asyncio
@pytest.mark.parametrize("actions_only", [False, True])
async def test_discovery_without_an_approved_tool_rpc_closes_cleanly(
    monkeypatch: pytest.MonkeyPatch, actions_only: bool
) -> None:
    async with synthetic_server(monkeypatch, tools=actions_only) as state:
        opened = client()
        async with opened:
            discovered = await opened.discover()
            assert discovered.resources is (not actions_only)
            assert discovered.tools == ()
            assert state["calls"] == []
        assert opened._owner_task is not None and opened._owner_task.done()
        assert opened._transport is not None and opened._transport.failure is None


def test_search_mapping_requires_items_selector() -> None:
    search = replace(mapping("find", search=True), items_path=())
    with pytest.raises(source.MCPSourceError, match="^MCP source config$"):
        client(replace(config(tools=True), search=search))


@pytest.mark.parametrize(
    ("value", "code"), [("Q3\nplan", "schema"), ("a\x7fb", "schema"), ("x" * 2049, "limit")]
)
def test_a_returned_string_refuses_control_characters_as_schema_and_size_as_limit(
    value: str, code: str
) -> None:
    with pytest.raises(source.MCPSourceError, match=f"^MCP source {code}$"):
        source._string(value)


@pytest.mark.asyncio
async def test_a_listed_title_loom_cannot_show_is_replaced_by_the_identity(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async with synthetic_server(monkeypatch) as state, client() as remote:
        state["resource_title"] = "Q3\nplan"
        page = await remote.list_resources()
    assert [(item.resource_id, item.title) for item in page.items] == [(IDENTITY, IDENTITY)]


def test_a_tool_shared_by_search_and_read_must_pin_one_schema() -> None:
    conf = config(tools=True)
    assert conf.search is not None and conf.read is not None
    shared = replace(conf, read=replace(conf.read, name=conf.search.name))
    shared = replace(shared, approved_tools=(conf.search.name,))
    with pytest.raises(source.MCPSourceError, match="^MCP source config$"):
        client(shared)


def _setup_refused(conf: source.MCPSourceConfig) -> None:
    with pytest.raises(source.MCPSourceError, match="^MCP source config$"):
        client(conf)


def test_a_search_whose_rows_are_not_an_array_is_refused_at_setup() -> None:
    conf = config(tools=True)
    assert conf.search is not None
    conf.search.output_schema["properties"]["documents"] = {"type": "object"}
    _setup_refused(conf)


def test_an_items_path_through_a_non_object_is_refused_at_setup() -> None:
    conf = config(tools=True)
    assert conf.search is not None
    _setup_refused(replace(conf, search=replace(conf.search, items_path=("documents", "x"))))


@pytest.mark.parametrize(
    ("selector", "schema"),
    [("text", {"type": "integer"}), ("revision", {"type": "boolean"})],
)
def test_a_read_selector_the_schema_pins_to_a_non_string_is_refused_at_setup(
    selector: str, schema: dict[str, Any]
) -> None:
    conf = config(tools=True)
    assert conf.read is not None
    read = replace(conf.read, revision_path=("revision",) if selector == "revision" else None)
    read.output_schema["properties"][selector] = schema
    _setup_refused(replace(conf, read=read))


def test_a_selector_a_closed_object_leaves_out_is_refused_at_setup() -> None:
    conf = config(tools=True)
    assert conf.read is not None
    assert conf.read.output_schema["additionalProperties"] is False
    _setup_refused(replace(conf, read=replace(conf.read, id_path=("doc_id",))))


def test_a_shared_tool_compares_its_schemas_as_sent() -> None:
    # Python counts True and 1 equal; the advertised schema can match only one spelling.
    conf = config(tools=True)
    assert conf.search is not None
    # One output both roles can read: search rows under `documents`, a read at the root.
    output = copy.deepcopy(SEARCH_SCHEMA)
    output["properties"].update(copy.deepcopy(DOCUMENT_SCHEMA["properties"]))
    search = replace(conf.search, output_schema=output)
    read = replace(search, items_path=(), output_schema=copy.deepcopy(output))
    read = replace(read, input_schema=copy.deepcopy(search.input_schema))
    shared = replace(conf, search=search, read=read, approved_tools=(search.name,))
    client(shared)  # the same schemas are accepted
    search.input_schema["properties"]["flag"] = {"type": "boolean", "const": True}
    read.input_schema["properties"]["flag"] = {"type": "boolean", "const": 1}
    assert search.input_schema == read.input_schema
    _setup_refused(shared)


def test_a_cursor_a_closed_object_leaves_out_is_refused_at_setup() -> None:
    conf = paginated_config()
    assert conf.search is not None
    assert conf.search.output_schema["additionalProperties"] is False
    _setup_refused(replace(conf, search=replace(conf.search, next_cursor_path=("next",))))


@pytest.mark.asyncio
async def test_a_search_hit_title_loom_cannot_show_is_replaced_by_the_identity(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async with (
        synthetic_server(monkeypatch, tools=True) as state,
        client(config(tools=True)) as remote,
    ):
        state["document_title"] = ""
        page = await remote.search("alpha")
        assert [(item.resource_id, item.title) for item in page.items] == [(IDENTITY, IDENTITY)]
        # The session stays open for the next call.
        assert (await remote.search("beta")).items[0].title == IDENTITY


def test_a_selected_id_the_read_input_schema_refuses_is_refused_at_setup() -> None:
    conf = config(tools=True, approved_resource_ids=(IDENTITY,))
    assert conf.read is not None
    conf.read.input_schema["properties"]["value"] = {"type": "string", "maxLength": 8}
    _setup_refused(conf)


@pytest.mark.asyncio
async def test_a_title_the_schema_pins_elsewhere_is_replaced_by_the_identity(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    conf = config(tools=True)
    assert conf.search is not None
    rows = conf.search.output_schema["properties"]["documents"]["items"]
    rows["properties"]["title"] = {"type": "boolean"}
    async with synthetic_server(monkeypatch, tools=True) as state, client(conf) as remote:
        state["search_output_schema"] = conf.search.output_schema
        state["document_title"] = True
        page = await remote.search("alpha")
    assert [(item.resource_id, item.title) for item in page.items] == [(IDENTITY, IDENTITY)]

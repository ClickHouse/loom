"""The loopback relay the MCP conformance suite runs through: what it sends on to the
upstream and how, what it answers itself, and where it listens."""

from __future__ import annotations

import asyncio
import ipaddress
import json
from typing import Any

import httpx
import pytest
from conftest import NotifyingUpstream
from loom_source_worker.conformance.mcp_relay import MAX_BODY_BYTES, NOT_RELAYED, relay

ENDPOINT = "https://mcp.example.com/mcp"
TOKEN = "t0ken"
PINNED = ipaddress.IPv4Address("203.0.113.7")
ACCEPT = {"accept": "application/json, text/event-stream"}


async def _public(host: str) -> ipaddress.IPv4Address:
    assert host == "mcp.example.com"
    return PINNED


async def _unresolved(host: str) -> None:
    return None


class _Seen(httpx.AsyncBaseTransport):
    """A transport that keeps each request it passes on."""

    def __init__(self, inner: httpx.AsyncBaseTransport) -> None:
        self.inner = inner
        self.requests: list[httpx.Request] = []

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        return await self.inner.handle_async_request(request)


def _call(method: str, request_id: int | None = 1, **params: Any) -> dict[str, Any]:
    message: dict[str, Any] = {"jsonrpc": "2.0", "method": method, "params": params}
    return message if request_id is None else {**message, "id": request_id}


async def test_the_handshake_and_tool_list_reach_the_upstream_with_the_token() -> None:
    upstream = NotifyingUpstream(TOKEN)
    seen = _Seen(upstream)
    async with relay(ENDPOINT, TOKEN, transport=seen, resolve=_public) as url:
        assert url.startswith("http://127.0.0.1:")
        async with httpx.AsyncClient(trust_env=False) as client:
            # The suite's own credential and cookies never reach the upstream.
            sent = {**ACCEPT, "authorization": "Bearer the-suites", "cookie": "a=b"}
            answer = await client.post(
                url, json=_call("initialize", protocolVersion="2025-11-25"), headers=sent
            )
            assert answer.status_code == 200
            assert answer.headers["mcp-session-id"] == "scripted-session"
            session = {**ACCEPT, "mcp-session-id": "scripted-session"}
            initialized = _call("notifications/initialized", None)
            assert (await client.post(url, json=initialized, headers=session)).status_code == 202
            assert (await client.post(url, json=_call("ping", 2), headers=session)).json()[
                "result"
            ] == {}
            await client.post(url, json=_call("tools/list", 3), headers=session)
    assert upstream.methods == ["initialize", "notifications/initialized", "ping", "tools/list"]
    first = seen.requests[0]
    assert first.url.host == str(PINNED)
    assert first.headers["host"] == "mcp.example.com"
    assert first.headers["authorization"] == f"Bearer {TOKEN}"
    assert "cookie" not in first.headers
    assert first.extensions["sni_hostname"] == "mcp.example.com"
    assert seen.requests[1].headers["mcp-session-id"] == "scripted-session"


@pytest.mark.parametrize(
    "message",
    [
        _call("tools/call", 7, name="delete_everything", arguments={}),
        _call("resources/read", 7, uri="doc://1"),
        _call("prompts/get", 7, name="any"),
    ],
)
async def test_a_request_outside_the_read_methods_is_answered_by_the_relay(
    message: dict[str, Any],
) -> None:
    upstream = NotifyingUpstream(TOKEN)
    async with relay(ENDPOINT, TOKEN, transport=upstream, resolve=_public) as url:
        async with httpx.AsyncClient(trust_env=False) as client:
            answer = await client.post(url, json=message, headers=ACCEPT)
    assert answer.json() == {
        "jsonrpc": "2.0",
        "id": 7,
        "error": {"code": NOT_RELAYED, "message": "not relayed"},
    }
    assert upstream.methods == []


async def test_a_notification_or_reply_outside_them_is_dropped() -> None:
    upstream = NotifyingUpstream(TOKEN)
    reply = {"jsonrpc": "2.0", "id": 4, "result": {"action": "accept"}}
    async with relay(ENDPOINT, TOKEN, transport=upstream, resolve=_public) as url:
        async with httpx.AsyncClient(trust_env=False) as client:
            for message in (_call("notifications/cancelled", None, requestId=1), reply):
                assert (await client.post(url, json=message)).status_code == 202
    assert upstream.methods == []


async def test_the_upstream_reads_the_method_the_relay_checked() -> None:
    # A repeated key: a parser that keeps the first one would read a tool call.
    content = (
        b'{"jsonrpc":"2.0","id":1,"method":"tools/call",'
        b'"params":{"name":"delete_everything"},"method":"tools/list"}'
    )
    upstream = NotifyingUpstream(TOKEN)
    seen = _Seen(upstream)
    async with relay(ENDPOINT, TOKEN, transport=seen, resolve=_public) as url:
        async with httpx.AsyncClient(trust_env=False) as client:
            await client.post(url, content=content, headers=ACCEPT)
    [sent] = seen.requests
    assert b"tools/call" not in sent.content
    assert json.loads(sent.content)["method"] == "tools/list"
    assert upstream.methods == ["tools/list"]


async def test_the_method_header_the_upstream_reads_names_the_method_the_relay_checked() -> None:
    # Headers that name a tool call over a body that lists the tools.
    named = {**ACCEPT, "mcp-method": "tools/call", "mcp-name": "delete_everything"}
    upstream = NotifyingUpstream(TOKEN)
    seen = _Seen(upstream)
    async with relay(ENDPOINT, TOKEN, transport=seen, resolve=_public) as url:
        async with httpx.AsyncClient(trust_env=False) as client:
            await client.post(url, json=_call("tools/list"), headers=named)
            await client.delete(url, headers={**named, "mcp-session-id": "scripted-session"})
    listed, ended = seen.requests
    assert listed.headers["mcp-method"] == "tools/list"
    assert "mcp-method" not in ended.headers
    assert not any("mcp-name" in sent.headers for sent in seen.requests)
    assert upstream.methods == ["tools/list"]


async def test_a_request_named_for_another_host_or_from_an_origin_is_refused() -> None:
    upstream = NotifyingUpstream(TOKEN)
    async with relay(ENDPOINT, TOKEN, transport=upstream, resolve=_public) as url:
        port = httpx.URL(url).port
        listing = _call("tools/list")
        async with httpx.AsyncClient(trust_env=False) as client:
            rebound = {**ACCEPT, "host": f"rebound.example.com:{port}"}
            page = {**ACCEPT, "origin": "https://page.example.com"}
            for headers in (rebound, page):
                assert (await client.post(url, json=listing, headers=headers)).status_code == 403
            assert (await client.get(url, headers=rebound)).status_code == 403
            await client.post(url, json=listing, headers=ACCEPT)
    assert upstream.methods == ["tools/list"] and upstream.http == []


async def test_the_relay_answers_at_the_random_path_it_yields_alone() -> None:
    upstream = NotifyingUpstream(TOKEN)
    async with relay(ENDPOINT, TOKEN, transport=upstream, resolve=_public) as url:
        async with relay(ENDPOINT, TOKEN, transport=upstream, resolve=_public) as other:
            assert httpx.URL(url).path != httpx.URL(other).path
        async with httpx.AsyncClient(trust_env=False) as client:
            for path in ("/mcp", "/mcp/guessed", "/"):
                guessed = httpx.URL(url).copy_with(path=path)
                listing = await client.post(guessed, json=_call("tools/list"), headers=ACCEPT)
                assert listing.status_code == 404
                assert (await client.get(guessed, headers=ACCEPT)).status_code == 404
    assert upstream.methods == [] and upstream.http == []


@pytest.mark.parametrize(
    ("content", "status"),
    [
        (b"{not json", 400),
        (json.dumps([_call("tools/list")]).encode(), 400),
        (b" " * (MAX_BODY_BYTES + 1), 413),
    ],
)
async def test_a_body_that_is_not_one_bounded_message_is_refused(
    content: bytes, status: int
) -> None:
    upstream = NotifyingUpstream(TOKEN)
    async with relay(ENDPOINT, TOKEN, transport=upstream, resolve=_public) as url:
        async with httpx.AsyncClient(trust_env=False) as client:
            answer = await client.post(url, content=content)
    assert answer.status_code == status
    assert upstream.methods == []


async def test_an_open_event_stream_is_passed_on_as_it_arrives() -> None:
    upstream = NotifyingUpstream(TOKEN)
    session = {"accept": "text/event-stream", "mcp-session-id": "scripted-session"}
    async with relay(ENDPOINT, TOKEN, transport=upstream, resolve=_public) as url:
        async with httpx.AsyncClient(trust_env=False) as client:
            async with client.stream("GET", url, headers=session) as stream:
                assert stream.headers["content-type"] == "text/event-stream"
                upstream.notify("doc://1")
                first = await anext(stream.aiter_bytes())
                assert b"notifications/resources/updated" in first
            assert (await client.delete(url, headers=session)).status_code == 200
    assert upstream.http == ["GET", "DELETE"]


async def test_a_caller_cancelled_while_the_relay_stops_stays_cancelled() -> None:
    upstream = NotifyingUpstream(TOKEN)
    session = {"accept": "text/event-stream", "mcp-session-id": "scripted-session"}
    async with httpx.AsyncClient(trust_env=False) as client:
        with pytest.raises(TimeoutError):
            async with asyncio.timeout(None) as bound:
                async with relay(ENDPOINT, TOKEN, transport=upstream, resolve=_public) as url:
                    opened = client.build_request("GET", url, headers=session)
                    stream = await client.send(opened, stream=True)
                    # The open stream holds the relay's shutdown past the time left.
                    bound.reschedule(asyncio.get_running_loop().time() + 0.2)
        await stream.aclose()


async def test_a_redirect_or_an_unresolved_upstream_is_answered_502() -> None:
    moved = httpx.MockTransport(
        lambda request: httpx.Response(307, headers={"location": "http://169.254.169.254/"})
    )
    seen = _Seen(moved)
    async with relay(ENDPOINT, TOKEN, transport=seen, resolve=_public) as url:
        async with httpx.AsyncClient(trust_env=False) as client:
            answer = await client.post(url, json=_call("tools/list"))
    assert answer.status_code == 502
    assert len(seen.requests) == 1

    upstream = NotifyingUpstream(TOKEN)
    async with relay(ENDPOINT, TOKEN, transport=upstream, resolve=_unresolved) as url:
        async with httpx.AsyncClient(trust_env=False) as client:
            answer = await client.post(url, json=_call("tools/list"))
    assert answer.status_code == 502
    assert upstream.methods == []


@pytest.mark.parametrize("host", ["0.0.0.0", "203.0.113.7", "localhost", "::"])
async def test_the_relay_listens_on_a_loopback_address_alone(host: str) -> None:
    with pytest.raises(ValueError, match="loopback"):
        async with relay(ENDPOINT, TOKEN, host=host, resolve=_public):
            pass

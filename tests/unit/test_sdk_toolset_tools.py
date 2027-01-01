"""`agent.tools(toolset=...)` is a minimal MCP client of the server.

It opens one session as the Agent (`initialize`, whose `clientInfo.name` is the Agent's
name and whose `_meta.loom` must echo the toolset and the reply ceiling asked for), reads
the listing once through every `tools/list` page and keeps each tool as the server listed
it. `execute()` sends one `tools/call` labelled as an HTTP call of the same op is (the
ambient or bound run, the turn and tool call ids, the caller type and client), with the
scope's user and session and, but on a search, code or tracker call, the Agent's
namespace in the arguments. It returns the result text whole; a refusal raises its typed
error with `raise_errors`; an answer that did not apply a sent field raises in every mode.
The Agent's audience goes into a call's arguments, never into a header MCP refuses, and
an Agent with one is refused a call of an op this SDK does not know.
Only a 404, the MCP transport's answer for a session the server no longer knows, opens
the session again and resends, a load that fails or is cancelled ends the session it
opened, and a failure to end the session is logged, never raised. An argument sent as a header that a header
cannot carry is refused by its name.

A fake MCP server on `httpx.MockTransport` answers, listing the server's own `context`
tools.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Callable
from typing import Any

import httpx
import pytest
from loom import Agent, AgentTools
from loom._mcp_client import PROTOCOL_VERSION, mcp_agent
from loom.errors import (
    DelegationRequired,
    LoomError,
    NotAppliedError,
    Overloaded,
    RateLimited,
    ValidationError,
)
from loom.ops import LOOM_OP_HELP, OPS
from loom.tools import framework_tools
from loom.toolset_tools import ToolsetTools

from server.transport import mcp_op, mcp_tools
from server.transport.mcp_identity import _client_name_to_agent

# The server's own `context` listing, as its MCP `tools/list` sends it.
LISTING: list[dict[str, Any]] = asyncio.run(mcp_tools._tools_descriptor(toolset="context"))
_ECHO = object()


class FakeMcp:
    """An MCP server: `initialize` with the echo `meta` (the asked-for toolset unless
    set) and `instructions` (none unless set), `tools/list` in `pages`, and `tools/call`
    answered by `on_call`."""

    def __init__(
        self,
        *,
        tools: list[dict[str, Any]] | None = None,
        pages: int = 2,
        meta: Any = _ECHO,
        version: str = PROTOCOL_VERSION,
        instructions: str | None = None,
        on_call: Callable[[dict[str, Any], int], dict[str, Any] | httpx.Response] | None = None,
    ) -> None:
        self.tools = LISTING if tools is None else tools
        self.pages = pages
        self.meta = meta
        self.version = version
        self.instructions = instructions
        self.on_call = on_call or (lambda params, n: _result({"found": True}, "ok"))
        self.requests: list[httpx.Request] = []
        self.sessions = 0

    def methods(self) -> list[str]:
        return [
            "DELETE" if r.method == "DELETE" else json.loads(r.content).get("method", "?")
            for r in self.requests
            if r.url.path == "/mcp"
        ]

    def calls(self) -> list[httpx.Request]:
        return [r for r in self.requests if r.url.path == "/mcp" and _method(r) == "tools/call"]

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if request.url.path == "/v1/run.begin":
            return httpx.Response(200, json={"run_id": "run-scope-1", "status": "running"})
        if request.url.path.startswith("/v1/"):
            return httpx.Response(200, json={})
        if request.method == "DELETE":
            return httpx.Response(200, json={"session_id": "", "run_closed": False})
        body = json.loads(request.content)
        method = body.get("method")
        if method == "initialize":
            self.sessions += 1
            toolset = request.url.params.get("toolset")
            meta = {"loom": {"toolset": toolset, "reply_chars": None}}
            result: dict[str, Any] = {"protocolVersion": self.version, "serverInfo": {}}
            if self.meta is _ECHO:
                result["_meta"] = meta
            elif self.meta is not None:
                result["_meta"] = self.meta
            if self.instructions is not None:
                result["instructions"] = self.instructions
            return _rpc(body, result, headers={"Mcp-Session-Id": f"s{self.sessions}"})
        if method == "notifications/initialized":
            return httpx.Response(202)
        if method == "tools/list":
            size = -(-len(self.tools) // self.pages) if self.tools else 1
            start = int((body.get("params") or {}).get("cursor") or 0)
            page: dict[str, Any] = {"tools": self.tools[start : start + size]}
            if start + size < len(self.tools):
                page["nextCursor"] = str(start + size)
            return _rpc(body, page)
        if method == "tools/call":
            reply = self.on_call(body["params"], len(self.calls()))
            return reply if isinstance(reply, httpx.Response) else _rpc(body, reply)
        raise AssertionError(f"unexpected MCP method {method}")


def _method(request: httpx.Request) -> str:
    return json.loads(request.content).get("method", "") if request.content else ""


def _rpc(body: dict[str, Any], result: dict[str, Any], **kw: Any) -> httpx.Response:
    headers = {"X-Request-Id": "rid-1", **kw.get("headers", {})}
    return httpx.Response(
        200, json={"jsonrpc": "2.0", "id": body["id"], "result": result}, headers=headers
    )


def _result(structured: dict[str, Any] | None, text: str, *, error: bool = False) -> dict[str, Any]:
    """A `tools/call` result, which `FakeMcp` answers in its JSON-RPC frame."""
    result: dict[str, Any] = {"content": [{"type": "text", "text": text}]}
    if structured is not None:
        result["structuredContent"] = structured
    if error:
        result["isError"] = True
    return result


def _agent(fake: FakeMcp, namespace: str = "support", **kw: Any) -> Agent:
    agent = Agent("acme", namespace, "bot", api_key="k", mentor_brief=False, **kw)
    # The transport's default headers stay, the audience among them.
    agent.transport._client = httpx.AsyncClient(
        base_url="http://example.invalid",
        transport=httpx.MockTransport(fake),
        headers=agent.transport._client.headers,
    )
    return agent


def _args(request: httpx.Request) -> dict[str, Any]:
    return json.loads(request.content)["params"]["arguments"]


async def test_one_session_and_one_paged_listing_serve_every_call() -> None:
    fake = FakeMcp(pages=2)
    agent = _agent(fake)
    tools = agent.tools(toolset="context")
    await asyncio.gather(*(tools.execute("loom_search", {"query": f"q{i}"}) for i in range(10)))
    methods = fake.methods()
    assert methods.count("initialize") == 1
    assert methods.count("notifications/initialized") == 1
    assert methods.count("tools/list") == 2  # both pages, once
    assert methods.count("tools/call") == 10
    first = fake.requests[0]
    assert first.url.params["toolset"] == "context" and "reply_chars" not in first.url.params
    assert first.headers["MCP-Protocol-Version"] == PROTOCOL_VERSION
    assert first.headers["Accept"] == "application/json, text/event-stream"
    assert all(r.headers["Mcp-Session-Id"] == "s1" for r in fake.calls())
    await tools.close()
    assert fake.methods()[-1] == "DELETE"
    assert fake.requests[-1].headers["Mcp-Session-Id"] == "s1"
    await agent.close()


async def test_definitions_keep_the_listing_unchanged_in_every_shape() -> None:
    agent = _agent(FakeMcp())
    async with agent.tools(toolset="context") as tools:
        names = [t["name"] for t in LISTING]
        assert [d["name"] for d in tools.definitions()] == names
        for fmt, key in (("generic", "parameters"), ("anthropic", "input_schema")):
            shaped = tools.definitions(fmt)
            assert [d["description"] for d in shaped] == [t["description"] for t in LISTING]
            assert [d[key] for d in shaped] == [t["inputSchema"] for t in LISTING]
        assert [d["function"]["parameters"] for d in tools.definitions("openai")] == [
            t["inputSchema"] for t in LISTING
        ]
        assert tools.has("loom_fetch") and not tools.has("loom_recall")
    await agent.close()


async def test_the_initialize_instructions_are_kept_for_the_model() -> None:
    """An MCP client's host gives its model the instructions `initialize` answered with;
    the helper keeps them for the app to do the same."""
    primer = "Search before you answer. Profile: prefers short replies."
    agent = _agent(FakeMcp(instructions=primer))
    tools = agent.tools(toolset="context")
    with pytest.raises(LoomError, match=r"call `await tools.load\(\)` before instructions"):
        _ = tools.instructions
    assert (await tools.load()).instructions == primer
    plain = _agent(FakeMcp())
    assert (await plain.tools(toolset="context").load()).instructions == ""
    await agent.close()
    await plain.close()


async def test_a_tool_that_runs_no_op_and_the_instructions_refuse_an_audience() -> None:
    """`loom_activate` answers the primer, and the `initialize` instructions hold the
    caller's own profile: no audience narrows either, so the server gives neither to a
    token bound to one. An Agent with an audience is refused them before anything reaches
    its model; a help call, which reads the op catalog, still goes. An Agent without one
    gets them."""
    activate = {"name": "loom_activate", "description": "Read the primer.", "inputSchema": {}}
    fake = FakeMcp(tools=[*LISTING, activate], instructions="the primer")
    agent = _agent(fake, audience="group:support")
    async with agent.tools(toolset="core+context") as tools:
        with pytest.raises(
            LoomError,
            match="loom_activate runs no op this SDK can keep to an audience, and this "
            "Agent's calls are read for 'group:support'",
        ):
            await tools.execute("loom_activate", {})
        with pytest.raises(LoomError, match="instructions hold the caller's own profile"):
            _ = tools.instructions
        assert await tools.execute("loom_op", {"op": "help"}) == "ok"
    assert [json.loads(c.content)["params"]["name"] for c in fake.calls()] == ["loom_op"]
    plain = _agent(fake)
    async with plain.tools(toolset="core+context") as tools:
        assert await tools.execute("loom_activate", {}) == "ok"
        assert tools.instructions == "the primer"
    await agent.close()
    await plain.close()


async def test_an_op_newer_than_this_sdk_refuses_an_audience_by_either_tool() -> None:
    """An op this SDK does not know has no applied check to show its answer kept to an
    audience, whether the model calls it by its own tool or through `loom_op`: an Agent
    with an audience is refused both before anything is sent. An Agent without one sends
    both, with no namespace added: the server may fill none into such an op, as into a
    tracker or code op."""
    newer = {"name": "loom_newer", "description": "A newer tool.", "inputSchema": {}}
    fake = FakeMcp(tools=[*LISTING, newer])
    agent = _agent(fake, audience="group:support")
    async with agent.tools(toolset="core+context") as tools:
        with pytest.raises(
            LoomError,
            match="loom_newer runs no op this SDK can keep to an audience, and this Agent's "
            "calls are read for 'group:support'",
        ):
            await tools.execute("loom_newer", {})
        with pytest.raises(
            LoomError,
            match="loom_op names 'reports.newer_op', no op this SDK can keep to an audience",
        ):
            await tools.execute("loom_op", {"op": "reports.newer_op", "arguments": {}})
    assert fake.calls() == []
    plain = _agent(fake)
    async with plain.tools(toolset="core+context") as tools:
        assert await tools.execute("loom_newer", {}) == "ok"
        assert await tools.execute("loom_op", {"op": "reports.newer_op", "arguments": {}}) == "ok"
        assert await tools.execute("loom_op", {"op": "tracker.newer_op", "arguments": {}}) == "ok"
    assert [_args(c) for c in fake.calls()] == [
        {},
        {"op": "reports.newer_op", "arguments": {}},
        {"op": "tracker.newer_op", "arguments": {}},
    ]
    await agent.close()
    await plain.close()


async def test_a_failed_session_end_is_logged_and_never_masks_the_block(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The server ends an idle session itself: a DELETE that fails, here as the server goes
    away, is logged, and the caller gets the error its block raised."""
    fake = FakeMcp()
    deletes: list[httpx.Request] = []

    def gone(request: httpx.Request) -> httpx.Response:
        if request.method == "DELETE":
            deletes.append(request)
            raise httpx.ConnectError("connection refused", request=request)
        return fake(request)

    agent = _agent(fake)
    agent.transport._client = httpx.AsyncClient(
        base_url="http://example.invalid", transport=httpx.MockTransport(gone)
    )
    with caplog.at_level("WARNING", logger="loom"), pytest.raises(ValueError, match="model"):
        async with agent.tools(toolset="context") as tools:
            await tools.execute("loom_search", {"query": "q"})
            raise ValueError("the model failed")
    assert any("ending the MCP session failed" in r.getMessage() for r in caplog.records)
    await tools.close()  # the session is forgotten: nothing is sent again
    assert len(deletes) == 1
    await agent.close()


async def test_a_404_opens_the_session_again_and_resends_once() -> None:
    fake = FakeMcp(
        on_call=lambda p, n: httpx.Response(404) if n == 1 else _result({"found": True}, "ok")
    )
    agent = _agent(fake)
    tools = await agent.tools(toolset="context").load()
    assert await tools.execute("loom_fetch", {"source_uri": "docs/a.md"}) == "ok"
    assert fake.methods().count("initialize") == 2
    assert len(fake.calls()) == 2
    assert fake.calls()[1].headers["Mcp-Session-Id"] == "s2"
    await agent.close()


@pytest.mark.parametrize("status", [404, 500])
async def test_no_other_failure_is_resent(status: int) -> None:
    fake = FakeMcp(on_call=lambda p, n: httpx.Response(status))
    agent = _agent(fake)
    tools = await agent.tools(toolset="context").load()
    with pytest.raises(LoomError):
        await tools.execute("loom_fetch", {"source_uri": "docs/a.md"})
    # A 404 opens the session once more and resends once; a 500 is never resent.
    assert len(fake.calls()) == (2 if status == 404 else 1)
    await agent.close()


async def test_a_protocol_version_mismatch_is_refused() -> None:
    agent = _agent(FakeMcp(version="2024-11-05"))
    with pytest.raises(LoomError, match="server speaks MCP 2024-11-05; this SDK speaks"):
        await agent.tools(toolset="context").load()
    await agent.close()


@pytest.mark.parametrize(
    "meta",
    [None, {"loom": {"toolset": "core", "reply_chars": None}}],
    ids=["an older server", "another toolset"],
)
async def test_a_toolset_the_server_did_not_apply_raises(meta: Any) -> None:
    fake = FakeMcp(meta=meta)
    agent = _agent(fake)
    with pytest.raises(NotAppliedError) as raised:
        await agent.tools(toolset="Context").load()
    assert raised.value.fields == ("toolset",) and not raised.value.stored
    assert "tools/list" not in fake.methods()
    await agent.close()


@pytest.mark.parametrize(
    "served",
    [{"meta": None}, {"version": "2024-11-05"}, {"tools": []}],
    ids=["an older server", "another protocol", "an empty listing"],
)
async def test_a_failed_load_ends_the_session_it_opened(served: dict[str, Any]) -> None:
    """`async with` runs no `close()` after an entry that raised, so the load ends the
    session its `initialize` opened before it raises."""
    fake = FakeMcp(**served)
    agent = _agent(fake)
    with pytest.raises(LoomError):
        async with agent.tools(toolset="context"):
            pass
    assert fake.methods()[-1] == "DELETE"
    assert fake.requests[-1].headers["Mcp-Session-Id"] == "s1"
    await agent.close()


async def test_a_cancelled_load_ends_the_session_it_opened() -> None:
    """A load cancelled while it reads the listing, as by a timeout around it, ends the
    session its `initialize` opened before the cancellation goes on."""
    fake = FakeMcp()
    listing = asyncio.Event()

    async def stalled(request: httpx.Request) -> httpx.Response:
        if _method(request) == "tools/list":
            listing.set()
            await asyncio.Event().wait()  # never answers
        return fake(request)

    agent = _agent(fake)
    agent.transport._client = httpx.AsyncClient(
        base_url="http://example.invalid", transport=httpx.MockTransport(stalled)
    )
    load = asyncio.create_task(agent.tools(toolset="context").load())
    await listing.wait()
    load.cancel()
    with pytest.raises(asyncio.CancelledError):
        await load
    assert fake.methods()[-1] == "DELETE"
    assert fake.requests[-1].headers["Mcp-Session-Id"] == "s1"
    await agent.close()


async def test_a_reply_ceiling_with_no_echo_raises() -> None:
    fake = FakeMcp()
    agent = _agent(fake)
    with pytest.raises(NotAppliedError) as raised:
        await agent.tools(toolset="context", reply_chars=20_000).load()
    assert raised.value.fields == ("reply_chars",)
    assert fake.requests[0].url.params["reply_chars"] == "20000"
    await agent.close()


async def test_each_call_is_labelled_as_an_http_call_is() -> None:
    fake = FakeMcp()
    agent = _agent(fake)
    tools = agent.tools(
        toolset="core+context", user_id="u1", session_id="s-7", client="support-app"
    )
    async with agent.run_scope(goal="answer"):
        await tools.execute("loom_search", {"query": "q"}, prompt_id="p1", tool_call_id="t1")
    bound = agent.tools(toolset="core+context", run_id="run-bound", user_id="u1")
    routed_args = {"op": "knowledge.catalog", "arguments": {"query": "x"}}
    await bound.execute("loom_op", routed_args)
    # The caller's arguments are left as they were.
    assert routed_args == {"op": "knowledge.catalog", "arguments": {"query": "x"}}
    await bound.execute("loom_op", {"op": "help", "query": "documents"})
    scoped, routed, help_call = fake.calls()
    assert scoped.headers["X-Loom-Run-Id"] == "run-scope-1"
    assert scoped.headers["x-loom-prompt-id"] == "p1"
    assert scoped.headers["x-loom-tool-call-id"] == "t1"
    assert routed.headers["X-Loom-Run-Id"] == "run-bound"
    for call in (scoped, routed):
        assert call.headers["x-loom-caller-type"] == "sdk"
    assert scoped.headers["X-Loom-Client"] == "support-app"
    assert routed.headers["X-Loom-Client"] == "loom-sdk"
    # A search reads the caller's home and own namespaces, so it names none.
    assert _args(scoped) == {"query": "q", "user_id": "u1", "session_id": "s-7"}
    assert _args(routed) == {
        "op": "knowledge.catalog",
        "arguments": {"query": "x", "user_id": "u1", "namespace": "support"},
    }
    # A help call reads only `op` and `query`.
    assert _args(help_call) == {"op": "help", "query": "documents"}
    await agent.close()


@pytest.mark.parametrize("argument", ["prompt_id", "tool_call_id"])
async def test_a_turn_id_a_header_cannot_carry_is_refused_by_its_name(argument: str) -> None:
    fake = FakeMcp()
    agent = _agent(fake)
    tools = await agent.tools(toolset="context").load()
    with pytest.raises(LoomError, match=f"^/mcp: not sent: {argument} must be printable"):
        await tools.execute("loom_fetch", {"source_uri": "docs/a.md"}, **{argument: "turn\n1"})
    assert not fake.calls()
    await agent.close()


async def test_the_automatic_run_labels_each_call_and_goes_into_a_write() -> None:
    """As over HTTP: a write the Agent's automatic run covers carries it in its arguments,
    inside `arguments` for `loom_op`, and every call carries it in the header."""
    fake = FakeMcp()
    agent = _agent(fake, auto_run=True)
    tools = agent.tools(toolset="core+context")
    written = {"op": "memory.set", "arguments": {"memory_key": "k", "value": "v"}}
    await tools.execute("loom_op", written)
    await tools.execute("loom_search", {"query": "q"})
    write, read = fake.calls()
    assert _args(write)["arguments"]["run_id"] == "run-scope-1"
    assert "run_id" not in written["arguments"]
    assert "run_id" not in _args(read)
    assert write.headers["X-Loom-Run-Id"] == read.headers["X-Loom-Run-Id"] == "run-scope-1"
    await agent.close()


async def test_a_bound_run_goes_into_a_write_in_place_of_the_automatic_run() -> None:
    """As `AgentTools` sends a bound run in a write's body: the write and its header name
    the bound run, never the automatic one; a run the write names is kept."""
    fake = FakeMcp()
    agent = _agent(fake, auto_run=True)
    tools = agent.tools(toolset="core+context", run_id="run-bound")
    await tools.execute(
        "loom_op", {"op": "memory.set", "arguments": {"memory_key": "k", "value": "v"}}
    )
    named = {"memory_key": "k", "value": "v", "run_id": "run-named"}
    await tools.execute("loom_op", {"op": "memory.set", "arguments": named})
    await tools.execute("loom_search", {"query": "q"})
    bound, kept, read = fake.calls()
    assert _args(bound)["arguments"]["run_id"] == "run-bound"
    assert _args(kept)["arguments"]["run_id"] == "run-named"
    assert "run_id" not in _args(read)
    assert {c.headers["X-Loom-Run-Id"] for c in (bound, kept, read)} == {"run-bound"}
    await agent.close()


async def test_a_run_scopes_run_goes_into_a_write() -> None:
    """As the Agent sends a write over HTTP inside a `run_scope`: a write that names no run
    carries the scope's run, as its header does, and a read's arguments stay as they were."""
    fake = FakeMcp()
    agent = _agent(fake)
    tools = agent.tools(toolset="core+context")
    async with agent.run_scope(goal="answer"):
        await tools.execute(
            "loom_op", {"op": "memory.set", "arguments": {"memory_key": "k", "value": "v"}}
        )
        await tools.execute("loom_search", {"query": "q"})
    write, read = fake.calls()
    assert _args(write)["arguments"]["run_id"] == "run-scope-1"
    assert "run_id" not in _args(read)
    assert write.headers["X-Loom-Run-Id"] == read.headers["X-Loom-Run-Id"] == "run-scope-1"
    await agent.close()


async def test_a_name_the_server_folds_is_warned_of(caplog: pytest.LogCaptureFixture) -> None:
    """The server takes the MCP client name as an agent id only lower-cased with each run
    of other characters one hyphen, and a client name it aliases as that alias: an Agent
    named otherwise writes over MCP under another id than over HTTP, and is told so."""
    warned: list[list[str]] = []
    for name in ("support-bot", "Helpdesk_Bot", "codex-mcp-client"):
        agent = Agent("acme", "support", name, api_key="k", mentor_brief=False)
        caplog.clear()
        with caplog.at_level("WARNING", logger="loom"):
            agent.tools(toolset="context")
        warned.append([r.getMessage() for r in caplog.records])
        await agent.close()
    assert warned[0] == []
    [folded] = warned[1]
    assert "'Helpdesk_Bot' is not an MCP agent id" in folded
    assert "ledgered as 'helpdesk-bot'" in folded
    [aliased] = warned[2]
    assert "ledgered as 'codex'" in aliased


@pytest.mark.parametrize(
    "name",
    [
        "support-bot",
        "Helpdesk_Bot",
        "sdk-python:bot",
        "codex-mcp-client",
        "Codex MCP Client",
        "a" * 80,
    ],
)
def test_the_agent_id_is_the_servers(name: str) -> None:
    assert mcp_agent(name) == _client_name_to_agent(name)


async def test_the_connection_runs_as_the_agent_and_in_its_namespace() -> None:
    fake = FakeMcp()
    agent = _agent(fake)
    tools = agent.tools(toolset="core+context")
    await tools.execute("loom_fetch", {"source_uri": "docs/a.md"})
    await tools.execute("loom_fetch", {"source_uri": "docs/a.md", "namespace": "team"})
    await tools.execute("loom_search", {"query": "q"})
    for op in ("knowledge.catalog", "tracker.answer", "code.ask", "search.query"):
        await tools.execute("loom_op", {"op": op, "arguments": {}})
    unnamed = _agent(fake, namespace="").tools(toolset="core+context")
    await unnamed.execute("loom_fetch", {"source_uri": "docs/a.md"})
    initialize = json.loads(fake.requests[0].content)["params"]
    assert initialize["clientInfo"]["name"] == "bot"
    sent = [_args(call) for call in fake.calls()]
    # A search reads the caller's home and own namespaces: the server drops one it names.
    assert [a.get("namespace") for a in sent[:3]] == ["support", "team", None]
    # As the server fills its default: not into a tracker op, nor into a code op.
    assert [a["arguments"].get("namespace") for a in sent[3:7]] == ["support", None, None, None]
    # An Agent that names no namespace leaves the token's default to the server.
    assert "namespace" not in sent[7]
    await agent.close()


async def test_a_refusal_is_text_unless_errors_are_raised() -> None:
    refusal = {"code": "VALIDATION_FAILED", "message": "query is required", "status": 422}
    fake = FakeMcp(on_call=lambda p, n: _result(refusal, "VALIDATION_FAILED: query", error=True))
    agent = _agent(fake)
    assert await agent.tools(toolset="context").execute("loom_search", {}) == (
        "VALIDATION_FAILED: query"
    )
    with pytest.raises(ValidationError) as raised:
        await agent.tools(toolset="context", raise_errors=True).execute("loom_search", {})
    assert raised.value.code == "VALIDATION_FAILED" and raised.value.status == 422
    assert raised.value.detail["message"] == "VALIDATION_FAILED: query"
    assert raised.value.request_id == "rid-1"
    await agent.close()


async def test_a_refusal_without_a_status_raises_its_codes_class_with_the_servers_wait() -> None:
    """MCP has no Retry-After header: a coded refusal or JSON-RPC error carries the wait in
    `retry_after_s`, and one that names no status takes the class its code names."""
    limited = {"code": "RATE_LIMITED", "error": "namespace tier spent", "retry_after_s": 7}
    busy = {"code": -32000, "message": "busy", "data": {"code": "OVERLOADED", "retry_after_s": 3}}

    def refuse(params: dict[str, Any], n: int) -> dict[str, Any] | httpx.Response:
        if n == 1:
            return _result(limited, "refused", error=True)
        return httpx.Response(200, json={"jsonrpc": "2.0", "id": 9, "error": busy})

    agent = _agent(FakeMcp(on_call=refuse))
    tools = agent.tools(toolset="context", raise_errors=True)
    with pytest.raises(RateLimited) as raised:
        await tools.execute("loom_search", {"query": "q"})
    assert raised.value.code == "RATE_LIMITED" and raised.value.retry_after_s == 7
    with pytest.raises(Overloaded) as overloaded:
        await tools.execute("loom_search", {"query": "q"})
    assert overloaded.value.retry_after_s == 3
    await agent.close()


@pytest.mark.parametrize("raise_errors", [False, True])
async def test_an_answer_that_did_not_apply_a_sent_field_always_raises(raise_errors: bool) -> None:
    fake = FakeMcp(
        on_call=lambda p, n: (
            _result({"results": [], "ignored_args": ["contains"]}, "{}")
            if p["name"] == "loom_search"
            else _result(None, "{}")
        )
    )
    agent = _agent(fake)
    tools = agent.tools(toolset="context", raise_errors=raise_errors)
    with pytest.raises(NotAppliedError) as raised:
        await tools.execute("loom_search", {"query": "q", "contains": "ERR_QUOTA"})
    assert raised.value.fields == ("contains",)
    # No structured answer is no proof that `items` was read.
    with pytest.raises(NotAppliedError, match="items"):
        await tools.execute("loom_fetch", {"items": [{"source_uri": "docs/a.md"}]})
    await agent.close()


def _echoed(params: dict[str, Any], n: int) -> dict[str, Any]:
    """A content answer that echoes the audience the call named, as a server that kept the
    answer to it does."""
    named = params["arguments"]
    inner = named.get("arguments") if params["name"] == "loom_op" else named
    return _result({"found": True, "audience": (inner or {}).get("audience")}, "ok")


async def test_the_agents_audience_goes_into_each_content_call_and_no_header() -> None:
    """MCP refuses the X-Loom-Audience header and takes an audience in a call's argument:
    each call of an op that answers content carries the Agent's, inside `arguments` for
    `loom_op`, and a call of an op that answers none carries none."""
    fake = FakeMcp(on_call=_echoed)
    agent = _agent(fake, audience="group:support")
    async with agent.tools(toolset="core+context") as tools:
        await tools.execute("loom_search", {"query": "q"})
        await tools.execute("loom_fetch", {"source_uri": "docs/a.md", "audience": "Group:Support"})
        for op in ("knowledge.catalog", "agents.connected"):
            await tools.execute("loom_op", {"op": op, "arguments": {}})
    search, fetch, catalog, connected = (_args(c) for c in fake.calls())
    assert search["audience"] == fetch["audience"] == "group:support"
    assert catalog["arguments"]["audience"] == "group:support"
    assert "audience" not in connected["arguments"]
    assert agent.transport._client.headers["X-Loom-Audience"] == "group:support"
    mcp = [r for r in fake.requests if r.url.path == "/mcp"]
    assert mcp and not any("X-Loom-Audience" in r.headers for r in mcp)
    await agent.close()


async def test_a_with_audience_block_names_the_audience_of_its_calls() -> None:
    """The innermost `with_audience` block around a call names the audience it is read
    for, as it does over HTTP: its content calls carry it and its instructions are
    refused, and a call after the block carries the Agent's own, here none."""
    fake = FakeMcp(on_call=_echoed)
    agent = _agent(fake)
    async with agent.tools(toolset="context") as tools:
        with agent.with_audience("group:support"):
            await tools.execute("loom_search", {"query": "q"})
            with pytest.raises(LoomError, match="instructions hold the caller's own profile"):
                _ = tools.instructions
        await tools.execute("loom_search", {"query": "q"})
    inside, after = (_args(c) for c in fake.calls())
    assert inside["audience"] == "group:support"
    assert "audience" not in after
    await agent.close()


@pytest.mark.parametrize("raise_errors", [False, True])
async def test_a_content_answer_without_the_audience_echo_always_raises(
    raise_errors: bool,
) -> None:
    """A server that did not keep the answer to the audience echoes none: the answer was
    read for the caller alone, which is never a tool result."""
    fake = FakeMcp(on_call=lambda p, n: _result({"found": True}, "ok"))
    agent = _agent(fake, audience="group:support")
    tools = agent.tools(toolset="context", raise_errors=raise_errors)
    with pytest.raises(NotAppliedError) as raised:
        await tools.execute("loom_fetch", {"source_uri": "docs/a.md"})
    assert raised.value.fields == ("audience",)
    with pytest.raises(NotAppliedError, match="audience"):
        await tools.execute("loom_op", {"op": "knowledge.catalog", "arguments": {}})
    await agent.close()


async def test_a_call_that_names_another_audience_raises() -> None:
    """As HTTP refuses a field that names another audience than the header, a call that
    names another than the Agent's is refused before it is sent; an Agent without one
    sends the call's own as it is."""
    fake = FakeMcp(on_call=_echoed)
    agent = _agent(fake, audience="group:support")
    tools = agent.tools(toolset="context")
    with pytest.raises(LoomError, match="loom_search names audience 'user:alice', but this"):
        await tools.execute("loom_search", {"query": "q", "audience": "user:alice"})
    assert fake.calls() == []
    plain = _agent(fake)
    await plain.tools(toolset="context").execute(
        "loom_search", {"query": "q", "audience": "public"}
    )
    assert _args(fake.calls()[0])["audience"] == "public"
    await agent.close()
    await plain.close()


@pytest.mark.parametrize("empty", ["", [], False, 0, None])
async def test_an_empty_loom_op_arguments_value_carries_the_audience_and_scope(
    empty: Any,
) -> None:
    """The server reads an empty `arguments` value of a `loom_op` call as no arguments and
    runs the op, so the call carries the Agent's audience, namespace and the scope's user as
    an object of arguments does."""
    fake = FakeMcp(on_call=_echoed)
    agent = _agent(fake, audience="group:support")
    async with agent.tools(toolset="context", user_id="u1") as tools:
        await tools.execute("loom_op", {"op": "knowledge.catalog", "arguments": empty})
    (call,) = fake.calls()
    assert _args(call)["arguments"] == {
        "user_id": "u1",
        "namespace": "support",
        "audience": "group:support",
    }
    await agent.close()


async def test_loom_op_arguments_that_are_no_object_go_as_they_are() -> None:
    """The server refuses a `loom_op` call whose `arguments` hold a value that is neither
    empty nor an object, and its refusal says why: the value goes unchanged."""
    refusal = {"code": "VALIDATION_FAILED", "error": "loom_op 'arguments' must be a JSON object"}
    fake = FakeMcp(on_call=lambda p, n: _result(refusal, "nothing ran", error=True))
    agent = _agent(fake, audience="group:support")
    async with agent.tools(toolset="context", user_id="u1") as tools:
        got = await tools.execute("loom_op", {"op": "knowledge.catalog", "arguments": ["q"]})
    assert got == "nothing ran"
    assert _args(fake.calls()[0])["arguments"] == ["q"]
    await agent.close()


async def test_a_long_result_is_returned_whole() -> None:
    long = "x" * 30_000
    agent = _agent(FakeMcp(on_call=lambda p, n: _result({"found": True}, long)))
    assert await agent.tools(toolset="context").execute("loom_fetch", "{}") == long
    await agent.close()


async def test_a_call_waits_for_its_answer_as_its_op_does_over_http() -> None:
    """`loom_query` runs `live.query`, whose declared timeout bounds the read of its
    `tools/call` as it bounds the op's HTTP call; the handshake and a call of an op that
    declares none keep the transport's."""
    fake = FakeMcp()
    agent = _agent(fake)
    async with agent.tools(toolset="context") as tools:
        await tools.execute("loom_query", {"calls": [{"op": "orders.list"}]})
        await tools.execute("loom_fetch", {"source_uri": "docs/a.md"})
    default = agent.transport._client.timeout.read
    query, fetch = (r.extensions["timeout"]["read"] for r in fake.calls())
    assert query == OPS["live.query"].client_timeout_s == 130
    assert fetch == default != query
    assert fake.requests[0].extensions["timeout"]["read"] == default
    await agent.close()


async def test_the_helper_and_the_verbs_name_no_tool_twice() -> None:
    agent = _agent(FakeMcp())
    async with agent.tools(toolset="context") as tools:
        names = [d["name"] for d in [*tools.definitions(), *agent.tools().definitions()]]
    assert len(names) == len(set(names))
    assert names.count("loom_fetch") == 1 and names.count("loom_read_parked") == 1
    await agent.close()


async def test_an_unloaded_or_empty_listing_raises() -> None:
    agent = _agent(FakeMcp(tools=[]))
    tools = agent.tools(toolset="context")
    with pytest.raises(LoomError, match=r"call `await tools.load\(\)` before definitions\(\)"):
        tools.definitions()
    with pytest.raises(LoomError, match=r"call `await tools.load\(\)` before has\(\)"):
        tools.has("loom_fetch")
    with pytest.raises(LoomError, match=r"before listing_sha256\(\)"):
        tools.listing_sha256()
    with pytest.raises(LoomError, match="toolset context lists no tools on this server"):
        await tools.load()
    await agent.close()


async def test_an_unlisted_tool_and_a_json_rpc_error_raise() -> None:
    def refuse(params: dict[str, Any], n: int) -> httpx.Response:
        error = {"code": -32602, "message": "reply_chars on the connection URL must be..."}
        return httpx.Response(200, json={"jsonrpc": "2.0", "id": 9, "error": error})

    agent = _agent(FakeMcp(on_call=refuse))
    tools = agent.tools(toolset="context")
    with pytest.raises(LoomError, match="loom_recall is not listed on toolset context"):
        await tools.execute("loom_recall", {"query": "q"})
    with pytest.raises(LoomError, match="MCP error -32602") as raised:
        await tools.execute("loom_search", {"query": "q"})
    assert raised.value.detail["rpc_code"] == -32602
    await agent.close()


CONSENT_LINK = "https://loom.example/consent/abc"
# A consent refusal as the server's MCP answers carry it: the body holds no link, and its
# step holds without one (`server.transport.mcp_refusals.server_failure`).
CONSENT_REFUSAL = {
    "code": "AUTH_INVALID",
    "message": "Consent needed.",
    "reason": "delegation_required",
    "category": "auth",
    "retryable": False,
    "next_step": "Ask the person the call acts for to consent again, then retry.",
    "status": 401,
}


@pytest.mark.parametrize("raise_errors", [False, True])
async def test_a_consent_refusal_raises_delegation_required(raise_errors: bool) -> None:
    """A 401 whose reason is `delegation_required` comes as a JSON-RPC error that names the
    code and, as the server sends it over MCP, no `consent_link`: the tool call raises
    `DelegationRequired` with an empty link in either mode."""

    def refuse(params: dict[str, Any], n: int) -> httpx.Response:
        message = "loom_search failed. AUTH_INVALID (delegation_required): Consent needed."
        error = {"code": -32000, "message": message, "data": CONSENT_REFUSAL}
        return httpx.Response(200, json={"jsonrpc": "2.0", "id": 9, "error": error})

    agent = _agent(FakeMcp(on_call=refuse))
    tools = agent.tools(toolset="context", raise_errors=raise_errors)
    with pytest.raises(DelegationRequired) as raised:
        await tools.execute("loom_search", {"query": "q"})
    assert raised.value.consent_link == ""
    assert raised.value.reason == "delegation_required"
    await agent.close()


async def test_a_consent_refusal_result_is_text_unless_errors_are_raised() -> None:
    """A tool result refused `delegation_required` whose body carries the link: with
    `raise_errors` it raises `DelegationRequired` carrying the link, which no message
    holds; otherwise the model reads the text, headed by the code and the reason, and
    never the link."""
    text = (
        f"AUTH_INVALID (delegation_required): Consent needed. Next: {CONSENT_REFUSAL['next_step']}"
    )
    body = {**CONSENT_REFUSAL, "consent_link": CONSENT_LINK}
    agent = _agent(FakeMcp(on_call=lambda p, n: _result(body, text, error=True)))
    said = await agent.tools(toolset="context").execute("loom_search", {"query": "q"})
    assert said == text and CONSENT_LINK not in said
    with pytest.raises(DelegationRequired) as raised:
        await agent.tools(toolset="context", raise_errors=True).execute("loom_search", {})
    assert raised.value.consent_link == CONSENT_LINK
    assert raised.value.reason == "delegation_required"
    assert CONSENT_LINK not in str(raised.value)
    await agent.close()


async def test_a_streamed_answer_is_refused() -> None:
    def stream(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200, text="event: message\n", headers={"content-type": "text/event-stream"}
        )

    agent = Agent("acme", "support", "bot", api_key="k", mentor_brief=False)
    agent.transport._client = httpx.AsyncClient(
        base_url="http://example.invalid", transport=httpx.MockTransport(stream)
    )
    with pytest.raises(LoomError, match="answered MCP as a stream"):
        await agent.tools(toolset="context").load()
    await agent.close()


async def test_a_listing_that_does_not_end_raises() -> None:
    fake = FakeMcp(tools=LISTING * 6, pages=len(LISTING) * 6)
    agent = _agent(fake)
    with pytest.raises(LoomError, match="tools/list did not end within 20 pages"):
        await agent.tools(toolset="context").load()
    await agent.close()


@pytest.mark.parametrize(
    ("kwargs", "message"),
    [
        ({"toolset": "context", "only": ["loom_search"]}, "apply to Loom's verbs"),
        ({"toolset": "context", "code_namespace": "repo"}, "apply to Loom's verbs"),
        ({"toolset": "context", "max_result_chars": 100}, "apply to Loom's verbs"),
        ({"toolset": "context", "max_result_chars": 8_000}, "apply to Loom's verbs"),
        ({"raise_errors": True}, "apply to a toolset's tools"),
        ({"reply_chars": 20_000}, "apply to a toolset's tools"),
        ({"client": "support-app"}, "apply to a toolset's tools"),
        ({"toolset": "context", "client": "support\napp"}, "/mcp: not sent: client must be"),
        ({"toolset": ""}, "toolset must name an MCP listing"),
        ({"toolset": "x" * 65}, "toolset must name an MCP listing"),
        ({"toolset": "+"}, "toolset must name an MCP listing"),
        ({"toolset": "context", "reply_chars": 0}, "reply_chars must be a whole number"),
        ({"toolset": "context", "reply_chars": True}, "reply_chars must be a whole number"),
        (
            {"toolset": "context", "reply_chars": 1_000_001},
            "reply_chars must be a whole number from 1 to 1,000,000",
        ),
    ],
)
async def test_the_argument_rules_hold_both_ways(kwargs: dict[str, Any], message: str) -> None:
    agent = _agent(FakeMcp())
    with pytest.raises(LoomError, match=message):
        agent.tools(**kwargs)
    assert isinstance(agent.tools(), AgentTools)
    assert isinstance(agent.tools(toolset="core+context"), ToolsetTools)
    await agent.close()


@pytest.mark.parametrize(
    "named",
    [
        {"user_id": "u1"},
        {"session_id": "s1"},
        {"run_id": "r1"},
        {"only": ["loom_search"]},
        {"max_result_chars": 100},
        {"max_result_chars": 8_000},
    ],
)
async def test_a_framework_refuses_the_verbs_options_beside_tools(named: dict[str, Any]) -> None:
    agent = _agent(FakeMcp())
    tools = await agent.tools(toolset="context").load()
    options: dict[str, Any] = {
        "user_id": None,
        "session_id": None,
        "run_id": None,
        "only": None,
        "max_result_chars": None,
    }
    assert framework_tools(agent, tools, **options) is tools
    with pytest.raises(LoomError, match="apply to Loom's verbs; tools carries its own scope"):
        framework_tools(agent, tools, **{**options, **named})
    assert isinstance(framework_tools(agent, None, **{**options, **named}), AgentTools)
    await agent.close()


def test_a_help_call_is_read_as_the_server_reads_one() -> None:
    assert mcp_op.LOOM_OP_HELP_NAMES == LOOM_OP_HELP


def _file_list() -> dict[str, Any]:
    return {
        "results": [{"path": "src/a.py"}, {"path": "lib/b.ts"}],
        "retrieval_risk": "low",
        "retrieval_confidence": 0.94,
        "trace_run_id": "a" * 32,
        "as_of": {"commit": "b" * 9},
        "note": "More hits with bodies=auto.",
    }


@pytest.mark.parametrize("direct", [False, True])
async def test_compact_paths_hands_the_host_the_exact_receipt_before_returning(direct):
    answer = _file_list()
    text = json.dumps(answer)
    listing = await mcp_tools._tools_descriptor(toolset="coding")
    fake = FakeMcp(tools=listing, on_call=lambda *_: _result(answer, text))
    agent = _agent(fake)
    args = {"query": "where are jobs queued", "bodies": "paths"}
    name = "loom_code_search" if direct else "loom_op"
    if not direct:
        args = {"op": "code.search", "arguments": args}
    saved: list[str] = []

    async def store(receipt: str) -> None:
        saved.append(receipt)

    async with agent.tools(toolset="coding") as tools:
        assert await tools.execute(name, args) == text
        for callback in (store, saved.append):
            compact = await tools.execute(name, args, compact_paths=callback)
            assert compact == "src/a.py\nlib/b.ts\nMore hits with bodies=auto."
        assert saved == [text, text]
        answer.pop("note")
        text = json.dumps(dict(reversed(list(answer.items()))))
        assert await tools.execute(name, args, compact_paths=store) == "src/a.py\nlib/b.ts"
        assert saved[-1] == text
    await agent.close()


async def test_path_receipts_never_hide_qualifications_or_other_tool_results():
    reply: dict[str, Any] = {}
    fake = FakeMcp(on_call=lambda *_: reply)
    agent = _agent(fake)
    saved: list[str] = []
    args = {"op": "code.search", "arguments": {"bodies": "paths", "query": "process jobs"}}
    async with agent.tools(toolset="context") as tools:
        for extra in (
            {"partial": True},
            {"retrieval_risk": "medium"},
            {"retrieval_confidence": True},
            {"as_of": {"commit": "b" * 9, "stale": True}},
            {"as_of": {}},
            {"trace_run_id": ""},
            {"note": "Some sources could not be checked."},
            {"abstain": True},
            {"degraded": ["slow"]},
            {"lessons": ["read me"]},
            {"next_cursor": "later"},
            {"results": []},
            {"results": [{"path": "a", "body": "source"}]},
            {"results": [{"path": f"{n}.py"} for n in range(6)]},
            {"results": [{"path": "x"}] * 2},
            *(
                {"results": [{"path": p}]}
                for p in [
                    "",
                    "-r",
                    "src/../x",
                    "/tmp/file",
                    "a//b",
                    "./x",
                    "x\ny",
                    "x\u202ey",
                    "src/a b",
                    "x" * 1025,
                    None,
                ]
            ),
        ):
            answer = _file_list() | extra
            text = json.dumps(answer)
            reply = _result(answer, text)
            assert await tools.execute("loom_op", args, compact_paths=saved.append) == text
        answer = _file_list()
        text = json.dumps(answer)
        reply = _result(answer, text)
        for other in (
            {"op": "code.grep", "arguments": {"bodies": "paths"}},
            {"op": "code.search", "arguments": {"bodies": "paths", "explain": True}},
            {"op": "code.search", "arguments": {"bodies": "preview"}},
        ):
            assert await tools.execute("loom_op", other, compact_paths=saved.append) == text
        for reply in (
            _result(answer, text, error=True),
            _result(answer, "warning\n" + text),
            _result(answer, '{"retrieval_risk":"high",' + text[1:]),
            _result(answer, text.replace('"path":', '"path":"conflict","path":', 1)),
            _result(answer, text) | {"_meta": {"reason": "unknown"}},
            _result(answer, text) | {"isError": None},
            _result(answer, text)
            | {"content": [{"type": "text", "text": text, "annotations": {}}]},
            _result(answer, json.dumps(answer | {"partial": True})),
            _result(None, text),
        ):
            assert (
                await tools.execute("loom_op", args, compact_paths=saved.append)
                == reply["content"][0]["text"]
            )
        assert not saved
        reply = _result(answer, text)

        def failed(receipt: str) -> None:
            raise RuntimeError("cannot save")

        with pytest.raises(RuntimeError, match="cannot save"):
            await tools.execute("loom_op", args, compact_paths=failed)
    await agent.close()

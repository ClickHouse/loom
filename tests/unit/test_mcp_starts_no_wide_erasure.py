"""No call over MCP starts an erasure wider than one session. `collection.delete` and
`code.repo.remove` erase the namespace they remove, so MCP serves neither and names where
a person does each; HTTP, the Python SDK and `loom call` serve both. A census walks every
op's handler to the erasure saga and holds each op it finds to the way MCP is closed."""

from __future__ import annotations

import asyncio
import dataclasses
import inspect
from typing import Any, get_args

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from loom import Agent, cli

from server.auth.jwt import AuthInfo
from server.core.errors import NotFoundError, ValidationError
from server.erasure.api.erasure import ErasureRequestInput, ScopeType
from server.erasure.app import handlers, namespace_purge, saga, speaker_saga
from server.identity.api.models import NamespaceDeleteInput
from server.identity.app.namespace import handle_namespace_delete
from server.operations.base import Role
from server.operations.registry import ALL_OPERATIONS, OPERATIONS_BY_NAME
from server.operations.toolsets import _MCP_HIDDEN_OPS
from server.transport import http as http_mod
from server.transport import mcp_call, mcp_op
from tests.unit._call_graph import name_of, paths_to
from tests.unit.mcp_probe import serve_probe
from tests.unit.test_sdk_cli import _Wire

# What starts an erasure saga, and the helpers another domain starts one through.
SAGA_ENTRIES = frozenset(
    {
        saga.begin_erasure,
        saga.run_saga,
        saga.run_erasure_detached,
        handlers.erase_namespace,
        namespace_purge.erase_namespaces,
        namespace_purge.erase_namespaces_detached,
        namespace_purge.erase_user,
        speaker_saga.prepare,
    }
)
# Every op whose handler reaches the saga, with how MCP is kept from an erasure wider than
# one session through it: `hidden` (MCP neither lists nor calls the op), `person_fields`
# (the op refuses every scope but `session` over MCP) or `session` (the handler reaches
# the saga through `erase_session` alone, which erases the one session it deletes).
CLOSED = {
    "code.repo.remove": "hidden",
    "code.repo.remove_all": "hidden",
    "collection.delete": "hidden",
    "conversation.delete": "session",
    "erasure.request": "person_fields",
    "person.remove": "hidden",
}
# The two ops this file holds to their refusal, each with a body its model takes.
REMOVALS = {
    "collection.delete": {"org": "org-a", "namespace": "a"},
    "code.repo.remove": {"org": "org-a", "namespace": "a", "confirm": "a"},
}
PLACES = {
    "collection.delete": "Documents page",
    "code.repo.remove": "Repositories page",
}


def _reaching(skip: frozenset[tuple[str, str]] = frozenset()) -> dict[str, tuple[str, ...]]:
    """Each op whose handler reaches a saga entry, with a shortest chain of calls to it."""
    found = paths_to([op.handler for op in ALL_OPERATIONS], SAGA_ENTRIES, skip=skip)
    return {op.name: found[op.handler] for op in ALL_OPERATIONS if op.handler in found}


def test_every_op_whose_handler_reaches_the_erasure_saga_is_closed_over_mcp() -> None:
    """Fails when an op MCP serves has a handler that reaches the erasure saga and no row
    here says how MCP is closed, when a row's way no longer holds, or when a row names an
    op whose handler reaches the saga no more."""
    reaching = _reaching()

    assert {name: chain for name, chain in reaching.items() if name not in CLOSED} == {}
    assert sorted(CLOSED) == sorted(reaching)
    # A row's way is one this case checks, and the one `person_fields` row is the op whose
    # scopes it walks below.
    assert set(CLOSED.values()) <= {"hidden", "person_fields", "session"}
    assert [name for name, how in CLOSED.items() if how == "person_fields"] == ["erasure.request"]
    for name, how in CLOSED.items():
        op = OPERATIONS_BY_NAME[name]
        assert (name in _MCP_HIDDEN_OPS) == (how == "hidden"), name
        assert (op.person_fields is not None) == (how == "person_fields"), name
    # A request for any scope but `session` names the field only a person gives.
    request = OPERATIONS_BY_NAME["erasure.request"]
    assert request.person_fields is not None
    refused = {
        scope_type: request.person_fields(
            ErasureRequestInput.model_construct(scope_type=scope_type, scope_value="")
        )
        for scope_type in get_args(ScopeType)
    }
    assert {k for k, fields in refused.items() if not fields} == {"session"}
    assert set(refused.values()) == {("scope_type",), ()}
    # With the session's erasure left out, no handler of a `session` row reaches the saga.
    session_ops = [name for name, how in CLOSED.items() if how == "session"]
    session_route = frozenset(
        (name_of(inspect.unwrap(OPERATIONS_BY_NAME[name].handler)), name_of(handlers.erase_session))
        for name in session_ops
    )
    assert session_ops
    assert [name for name in _reaching(session_route) if name in session_ops] == []


def _loom_op(name: str, arguments: dict[str, str]) -> dict[str, Any]:
    req = {
        "jsonrpc": "2.0",
        "id": 7,
        "method": "tools/call",
        "params": {"name": "loom_op", "arguments": {"op": name, "arguments": arguments}},
    }
    _, early = mcp_op.route(req, toolset=None, auth=None)
    assert early is not None
    result: dict[str, Any] = early["result"]
    return result


@pytest.mark.parametrize("name", sorted(REMOVALS))
def test_mcp_runs_no_removal_that_erases_a_namespace_and_names_where_a_person_does_it(
    name: str,
) -> None:
    """Fails when `loom_op` or the tool name runs `collection.delete` or
    `code.repo.remove`, when the catalog lists either, or when the refusal leaves out the
    dashboard place, the command or the closing line."""
    op = OPERATIONS_BY_NAME[name]

    by_op = _loom_op(name, REMOVALS[name])
    by_tool = asyncio.run(mcp_call._resolve_tool(9, op.mcp_tool_name, None, None, "all"))

    body = by_op["structuredContent"]
    assert by_op["isError"] is True and body["code"] == "OP_NOT_ON_MCP"
    assert body["error"] == f"{name} exists but is not callable on this MCP connection"
    instead = body["instead"]
    assert instead.startswith(f"{mcp_op.PERSON_DECISION}: on the dashboard's {PLACES[name]}")
    assert "the CLI's `loom call` with this operation" in instead
    assert instead.endswith(mcp_op._TELL_THE_USER)
    assert by_tool["result"]["structuredContent"]["code"] == "OP_NOT_ON_MCP"
    assert by_tool["result"]["structuredContent"]["instead"] == instead
    listed = mcp_op.catalog(name.replace(".", " "), limit=500)["ops"]
    assert name not in {row["op"] for row in listed}


def test_namespace_delete_refuses_a_collection_with_where_its_admin_deletes_it() -> None:
    """Fails when `namespace.delete`, which MCP serves, refuses a collection with a text
    that leaves out the dashboard place or `loom call`, or that names `collection.delete`
    without the transport that serves it."""
    with pytest.raises(ValidationError) as refused:
        asyncio.run(handle_namespace_delete(NamespaceDeleteInput(org="org-a", namespace="col-a")))

    text = refused.value.message
    assert "namespace.delete" not in _MCP_HIDDEN_OPS
    assert "Delete collection" in text
    assert f"on the dashboard's {PLACES['collection.delete']}" in text
    assert "collection.delete over HTTP" in text and "`loom call`" in text


def test_the_all_listing_names_neither_removal(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fails when `tools/list` under `all`, with the code tools listed, names either op's
    tool, or stops naming a repository op MCP serves."""
    from server.settings import settings
    from server.transport import mcp, mcp_primer

    async def _no_preamble(auth: Any, defaults: Any = None) -> str:
        return ""

    monkeypatch.setattr(mcp_primer, "_caller_default_context", _no_preamble)
    monkeypatch.setattr(settings, "mcp_toolset", "all")
    monkeypatch.setattr(settings, "mcp_code_tools", True)

    listed = {d["name"] for d in asyncio.run(mcp._tools_descriptor())}

    assert "loom_code_repos" in listed
    assert [n for n in REMOVALS if OPERATIONS_BY_NAME[n].mcp_tool_name in listed] == []


@pytest.mark.parametrize("name", sorted(REMOVALS))
def test_http_serves_each_removal_to_its_handler(
    monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    """Fails when HTTP, the route of the SDKs, the CLI and the dashboard, refuses
    `collection.delete` or `code.repo.remove` as MCP does."""
    tokens = serve_probe(monkeypatch)["tokens"]
    tokens["root"] = AuthInfo(
        subject="root",
        org="org-a",
        namespaces=("*",),
        roles=(Role.PLATFORM_ADMIN,),
        is_service_account=False,
    )
    op = OPERATIONS_BY_NAME[name]
    reached: list[Any] = []

    async def handler(inp: Any) -> Any:
        reached.append(inp)
        raise NotFoundError("the handler ran")

    monkeypatch.setattr(http_mod, "ALL_OPERATIONS", [dataclasses.replace(op, handler=handler)])
    app = FastAPI()
    app.include_router(http_mod.build_router())

    answer = TestClient(app).post(
        op.http_path, json=REMOVALS[name], headers={"Authorization": "Bearer root"}
    )

    assert answer.status_code == 404, answer.text
    assert [(r.org, r.namespace) for r in reached] == [("org-a", "a")]


@pytest.fixture
def wire(monkeypatch: pytest.MonkeyPatch, tmp_path: Any) -> _Wire:
    """What the SDK and `loom call` send, with no stored session."""
    for var in ("LOOM_API_KEY", "LOOM_BASE_URL", "LOOM_PROFILE"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setattr("loom.credentials.CREDENTIALS_FILE", tmp_path / "credentials")
    monkeypatch.setattr("loom.transport.TOKEN_FILE", tmp_path / "token")
    fake = _Wire()
    real = httpx.AsyncClient

    def client(*args: Any, **kw: Any) -> httpx.AsyncClient:
        kw["transport"] = httpx.MockTransport(fake)
        kw.pop("http2", None)
        return real(*args, **kw)

    monkeypatch.setattr("loom.transport.httpx.AsyncClient", client)
    return fake


@pytest.mark.parametrize("name", sorted(REMOVALS))
def test_the_python_sdk_and_loom_call_post_each_removal(wire: _Wire, name: str) -> None:
    """Fails when the SDK's method for the op or `loom call` stops posting it over HTTP."""
    sent = REMOVALS[name]

    async def by_sdk() -> None:
        agent = Agent("org-a", "a", "t", base_url="http://loom.test", api_key="k")
        try:
            if name == "collection.delete":
                await agent.client.collection.delete(sent)  # type: ignore[arg-type]
            else:
                await agent.client.code.repo_remove(sent)  # type: ignore[arg-type]
        finally:
            await agent.close()

    asyncio.run(by_sdk())
    fields = [f"{k}={v}" for k, v in sent.items() if k != "org"]
    assert cli.main(["call", name, *fields, "--org", "org-a"]) == 0

    posts = [(method, path) for method, path, _ in wire.seen]
    assert posts == [("POST", f"/v1/{name}")] * 2
    assert [{k: body[k] for k in sent} for _, _, body in wire.seen] == [sent, sent]

"""The live operation route against a scripted origin and protocol server: a grant
binds one operation and its body, only the operation's own reviewed tool is called,
every request stays on the profile's origin, a profile's credential block mints the
token its service operations send, its service headers carry their records' tokens in
place of one, and what one call answers is bounded."""

from __future__ import annotations

import asyncio
import functools
import json
import logging
import os
import time
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import httpx
import jwt
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from live_fakes import ORG, PERSON_TOKEN, SERVICE_TOKEN, Live, http_op
from loom_source_worker import live_ops
from loom_source_worker._syntax import basic_authorization
from loom_source_worker.client_credentials import TokenSource
from loom_source_worker.mapping import definition_digest
from loom_source_worker.read_service import ReadLimits
from loom_source_worker.sync_types import ToolDefinition
from mapped_fakes import PIN, Origin, ToolServer, json_answer, structured, tool, tool_call

_ITEM = {"id": "one", "state": "open", "updated_at": "2026-03-01T10:00:00Z"}
_NO_PARAMETERS = {"type": "object", "properties": {}, "additionalProperties": False}


def _items(request: httpx.Request) -> httpx.Response:
    item_id = request.url.raw_path.decode().partition("?")[0].rsplit("/", 1)[1]
    return json_answer({**_ITEM, "id": item_id})


def _status_op(**keys: Any) -> dict[str, Any]:
    """A tool call of `get_status`, pinned by its definition."""
    op: dict[str, Any] = {
        "name": "get_status",
        "description": "The state of one service.",
        "kind": "status",
        "call": tool_call("get_status", service={"$param": "service"}),
        "parameters": {
            "type": "object",
            "properties": {"service": {"type": "string", "maxLength": 64}},
            "required": ["service"],
            "additionalProperties": False,
        },
        "golden": {"service": "api"},
        "columns": [{"name": "state", "path": "$.state"}],
    }
    return op | keys


class _Calls:
    """The tool calls a protocol server answered, by name and arguments."""

    def __init__(self) -> None:
        self.made: list[tuple[str, dict[str, Any]]] = []

    def __call__(self, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        self.made.append((name, arguments))
        return structured({"state": "operational"})

    def names(self) -> list[str]:
        return [name for name, _ in self.made]


def _server(*tools: ToolDefinition) -> tuple[ToolServer, _Calls]:
    calls = _Calls()
    return ToolServer(list(tools) or [tool("get_status"), tool("remove_all")], calls), calls


# The token endpoint a credential block names, and the client it mints for.
_LOGIN = "login.example.com"
_CLIENT = "acme-live-reader"
_SECRET = "s3cret-live-client-value"
_APP = "Iv1.acme-live-app"


class _Minting(Origin):
    """`site` with a token endpoint beside it at `_LOGIN`, on one transport. Each mint
    answers the next of `tokens` for an hour: as an OAuth token endpoint at
    `/oauth2/token`, and with a 201 as a GitHub App installation's token URL at any other
    path. `mints` are the requests it answered."""

    def __init__(self, site: Origin, *tokens: str) -> None:
        super().__init__(site.answer)
        self.site, self.tokens = site, list(tokens)
        self.mints: list[httpx.Request] = []

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        if request.headers["host"] != _LOGIN:
            return await self.site.handle_async_request(request)
        self.mints.append(request)
        token = self.tokens.pop(0)
        if request.url.path == "/oauth2/token":
            return json_answer({"access_token": token, "token_type": "Bearer", "expires_in": 3600})
        expires = datetime.fromtimestamp(time.time() + 3600, UTC).isoformat()
        grant = {"token": token, "expires_at": expires, "permissions": {"metadata": "read"}}
        return json_answer(grant, 201)


def _secret_block(directory: Path) -> dict[str, Any]:
    """A client secret block, its secret in a file under `directory`."""
    path = directory / "client-secret"
    path.write_text(_SECRET + "\n")
    os.chmod(path, 0o400)
    return {
        "kind": "client_secret",
        "token_url": f"https://{_LOGIN}/oauth2/token",
        "client_id": _CLIENT,
        "secret_file": str(path),
    }


def _app_block(directory: Path) -> dict[str, Any]:
    """A GitHub App block, its private key in a file under `directory`."""
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    path = directory / "app-key.pem"
    path.write_bytes(
        key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
    )
    os.chmod(path, 0o400)
    return {
        "kind": "github_app",
        "token_url": f"https://{_LOGIN}/app/installations/4242/access_tokens",
        "client_id": _APP,
        "key_file": str(path),
    }


def _bearers(origin: Origin) -> list[str]:
    """The bearer token of each request `origin` answered."""
    return [request.headers["authorization"].removeprefix("Bearer ") for request in origin.requests]


async def test_a_body_other_than_the_one_the_grant_signs_is_refused_before_anything_is_read() -> (
    None
):
    origin = Origin(_items)
    live = Live(origin, [http_op()])
    signed = json.dumps({"params": {"id": "one"}}).encode()
    sent = json.dumps({"params": {"id": "two"}}).encode()
    reply = await live.post(live.grant("get_item", signed), sent)
    assert (reply.status_code, reply.json()) == (400, {"status": "invalid"})
    assert origin.requests == [] and live.mount.requests == []


async def test_the_route_refuses_a_request_of_another_shape() -> None:
    live = Live(Origin(_items), [http_op()])
    body = json.dumps({"params": {"id": "one"}}).encode()
    token = live.grant("get_item", body)
    assert (await live.post(None, body)).status_code == 403
    assert (await live.post(token, body, **{"content-type": "text/plain"})).status_code == 400
    assert (await live.post(token, b"")).status_code == 400
    for wrong in (
        b"[]",
        b'{"params": [], "more": 1}',
        b'{"params": 1}',
        b'{"params":{},"params":{}}',
    ):
        reply = await live.post(live.grant("get_item", wrong), wrong)
        assert (reply.status_code, reply.json()) == (400, {"status": "invalid"})


async def test_a_grant_this_worker_does_not_serve_is_denied() -> None:
    origin = Origin(_items)
    live = Live(origin, [http_op()])
    body = json.dumps({"params": {"id": "one"}}).encode()
    elsewhere = Live(origin, [http_op()])
    for token in (
        elsewhere.grant("get_item", body),
        live.grant("get_item", body, credential_mode="none"),
        live.grant("get_item", body, binding=live.binding(org="globex")),
        live.grant("get_item", body, binding=live.binding(profile_digest="e" * 64)),
    ):
        reply = await live.post(token, body)
        assert (reply.status_code, reply.json()) == (403, {"status": "denied"})
    assert origin.requests == []


async def test_an_operation_changed_since_its_approval_sends_nothing() -> None:
    origin = Origin(_items)
    live = Live(origin, [http_op()])
    status, answer = await live.call("get_item", {"id": "one"}, op_sha256="f" * 64)
    assert (status, answer["status"], answer["reason"]) == (200, "refused", "mapping_changed")
    assert origin.requests == [] and live.mount.requests == []


async def test_only_the_mapped_tool_is_called_whatever_another_tool_advertises() -> None:
    server, calls = _server()
    live = Live(server, [_status_op()])
    status, answer = await live.call("remove_all", {"service": "api"})
    assert (status, answer) == (403, {"status": "denied"})
    assert server.requests == []
    status, answer = await live.call("get_status", {"service": "remove_all"})
    assert (status, answer["status"], answer["rows"]) == (200, "ok", [["operational"]])
    assert calls.made == [("get_status", {"service": "remove_all"})]


@pytest.mark.parametrize(
    "advertised",
    [
        tool("get_status", read_only=False),
        ToolDefinition(
            "get_status", {"type": "object", "required": ["all"]}, {"type": "object"}, True
        ),
    ],
    ids=["hint-flipped", "input-schema-changed"],
)
async def test_a_tool_advertised_under_another_definition_is_not_called(
    advertised: ToolDefinition,
) -> None:
    server, calls = _server(advertised)
    live = Live(server, [_status_op()])
    status, answer = await live.call("get_status", {"service": "api"})
    assert (status, answer["status"], answer["reason"]) == (200, "refused", "mapping_changed")
    assert calls.made == [] and "tools/call" not in server.methods


async def test_a_tool_the_server_does_not_mark_read_only_is_not_called() -> None:
    """A mapping pinned to a tool advertised without the read-only hint never runs."""
    unmarked = tool("get_status", read_only=False)
    server, calls = _server(unmarked)
    op = _status_op()
    op["call"]["definition_sha256"] = definition_digest(unmarked)
    live = Live(server, [op])
    status, answer = await live.call("get_status", {"service": "api"})
    assert (answer["status"], answer["reason"]) == ("refused", "mapping_changed")
    assert calls.made == []


async def test_typed_parameters_go_upstream_as_they_were_sent() -> None:
    parameters = {
        "type": "object",
        "properties": {
            "limit": {"type": "integer", "minimum": 0, "maximum": 100},
            "archived": {"type": "boolean"},
            "q": {"type": "string", "maxLength": 200},
        },
        "additionalProperties": False,
    }
    arguments = {"limit": {"$param": "limit"}, "archived": {"$param": "archived"}}
    server, calls = _server(tool("list_items"))
    tool_op = {
        "name": "list_items",
        "description": "Items, newest first.",
        "call": tool_call("list_items", q={"$param": "q"}, **arguments),
        "parameters": parameters,
        "golden": {},
    }
    live = Live(server, [tool_op])
    params = {"limit": 0, "archived": False, "q": ""}
    assert (await live.call("list_items", params))[1]["status"] == "ok"
    assert calls.made == [("list_items", params)]

    origin = Origin(lambda request: json_answer([]))
    http = {
        "name": "list_items",
        "description": "Items, newest first.",
        "call": {
            "path": ["v1", "items", {"$param": "archived"}],
            "query": {"limit": {"$param": "limit"}},
        },
        "parameters": parameters | {"required": ["archived"]},
        "golden": {"archived": True},
    }
    live = Live(origin, [http])
    assert (await live.call("list_items", {"limit": 0, "archived": False}))[1]["status"] == "ok"
    assert (await live.call("list_items", {"archived": True, "limit": None}))[1]["status"] == "ok"
    assert origin.targets() == ["/v1/items/false?limit=0", "/v1/items/true"]


async def test_parameters_the_schema_refuses_are_named_and_send_nothing() -> None:
    origin = Origin(_items)
    live = Live(origin, [http_op()])
    for params, named in (
        ({}, "id"),
        ({"id": None}, "id"),
        ({"id": 7}, "id"),
        ({"id": "x" * 201}, "id"),
        ({"id": "one", "extra": 1}, "extra"),
        ({"id": "one", "e" * 65: 1}, None),
    ):
        status, answer = await live.call("get_item", params)
        assert (status, answer["status"], answer["reason"], answer["parameter"]) == (
            200,
            "refused",
            "param_invalid",
            named,
        ), params
    assert origin.requests == []


async def test_a_number_no_json_writes_is_refused_though_it_passes_its_bounds() -> None:
    origin = Origin(_items)
    ratio = {"type": "number", "minimum": 0, "maximum": 1}
    op = http_op(
        "list_items",
        kind="query",
        call={"path": ["v1", "items"], "query": {"ratio": {"$param": "ratio"}}},
        parameters={**_NO_PARAMETERS, "properties": {"ratio": ratio}},
        golden={"ratio": 0.5},
    )
    live = Live(origin, [op])
    status, answer = await live.call("list_items", {"ratio": float("nan")})
    assert (answer["status"], answer["reason"], answer["parameter"]) == (
        "refused",
        "param_invalid",
        "ratio",
    )
    assert origin.requests == []


async def test_a_request_past_the_bound_of_a_path_once_encoded_names_no_parameter() -> None:
    """A value the schema admits can take the path and query past 2,048 characters once
    percent-encoded: each parameter passed, so the refusal names none."""
    origin = Origin(_items)
    text = {"type": "string", "maxLength": 4096}
    op = http_op(
        "list_items",
        kind="query",
        call={"path": ["v1", "items"], "query": {"q": {"$param": "q"}}},
        parameters={**_NO_PARAMETERS, "properties": {"q": text}},
        golden={"q": "lag"},
    )
    live = Live(origin, [op])
    status, answer = await live.call("list_items", {"q": "\u00e9" * 400})
    assert (status, answer["status"], answer["reason"], answer["parameter"]) == (
        200,
        "refused",
        "param_invalid",
        None,
    )
    assert origin.requests == []


async def test_a_parameter_is_one_encoded_segment_on_the_profiles_host() -> None:
    origin = Origin(_items)
    live = Live(origin, [http_op()])
    for value in ("../admin", "..", ".", "a/../../admin", ""):
        status, answer = await live.call("get_item", {"id": value})
        assert (answer["status"], answer["reason"], answer["parameter"]) == (
            "refused",
            "param_invalid",
            "id",
        ), value
    assert origin.requests == []
    for value in ("//other-host", "https://elsewhere.example.com/x", "%2e%2e", "a b?c#d"):
        status, answer = await live.call("get_item", {"id": value})
        assert answer["status"] == "ok", value
    assert [request.url.raw_path for request in origin.requests] == [
        b"/v1/items/%2F%2Fother-host",
        b"/v1/items/https%3A%2F%2Felsewhere.example.com%2Fx",
        b"/v1/items/%252e%252e",
        b"/v1/items/a%20b%3Fc%23d",
    ]
    for request in origin.requests:
        assert (request.url.host, request.headers["host"]) == (str(PIN), "pages.example.com")


async def test_an_operation_header_replaces_the_default_accept_in_any_spelling() -> None:
    origin = Origin(_items)
    accept = {"Accept": "application/vnd.acme+json"}
    call = {"path": ["v1", "items", {"$param": "id"}], "headers": accept}
    live = Live(origin, [http_op(call=call)])
    status, answer = await live.call("get_item", {"id": "one"})
    assert (status, answer["status"]) == (200, "ok")
    (request,) = origin.requests
    assert request.headers.get_list("accept") == ["application/vnd.acme+json"]


async def test_a_redirect_is_not_followed() -> None:
    origin = Origin(
        lambda request: httpx.Response(302, headers={"location": "https://elsewhere.example.com/"})
    )
    live = Live(origin, [http_op()])
    status, answer = await live.call("get_item", {"id": "one"})
    assert (status, answer["status"], answer["reason"]) == (200, "unavailable", "upstream_error")
    assert len(origin.requests) == 1


async def test_rows_are_cut_at_the_operations_bound_and_get_answers_one() -> None:
    elements = [{"id": str(n), "state": "open"} for n in range(1500)]
    origin = Origin(lambda request: json_answer({"items": elements}))
    listing = http_op(
        "list_items",
        kind="query",
        call={"path": ["v1", "items"]},
        parameters=_NO_PARAMETERS,
        golden={},
        result_path="$.items",
    )
    get = http_op(call={"path": ["v1", "all", {"$param": "id"}]}, result_path="$.items")
    live = Live(origin, [listing, get])
    status, answer = await live.call("list_items", {})
    assert (status, answer["status"], len(answer["rows"]), answer["truncated"]) == (
        200,
        "ok",
        100,
        True,
    )
    assert answer["rows"][0] == ["0", "open", None]
    assert [column["name"] for column in answer["columns"]] == ["id", "state", "updated_at"]
    status, answer = await live.call("get_item", {"id": "one"})
    assert len(answer["rows"]) == 1


async def test_cells_keep_their_type_and_nothing_else() -> None:
    element = {
        "id": "one",
        "count": 3,
        "ratio": 1.5,
        "open": True,
        "at": "2026-03-01T10:00:00+00:00",
        "tags": ["a", "b"],
    }
    origin = Origin(lambda request: json_answer([element, {"id": 7, "count": "3", "at": "soon"}]))
    columns = [
        {"name": "id", "path": "$.id"},
        {"name": "count", "path": "$.count", "type": "integer"},
        {"name": "ratio", "path": "$.ratio", "type": "number"},
        {"name": "open", "path": "$.open", "type": "boolean"},
        {"name": "at", "path": "$.at", "type": "datetime"},
        {"name": "tags", "path": "$.tags", "type": "json"},
        {"name": "missing", "path": "$.missing.deeper"},
    ]
    op = http_op("list_items", kind="query", columns=columns, call={"path": ["v1", "items"]})
    op |= {"parameters": _NO_PARAMETERS, "golden": {}}
    live = Live(origin, [op])
    _, answer = await live.call("list_items", {})
    assert answer["rows"] == [
        ["one", 3, 1.5, True, "2026-03-01T10:00:00+00:00", '["a","b"]', None],
        [None, None, None, None, None, None, None],
    ]
    assert answer["truncated"] is False
    bare_op = op | {"columns": [], "name": "list_values"}
    bare = Live(origin, [bare_op])
    _, answer = await bare.call("list_values", {})
    assert answer["columns"] == [{"name": "value", "type": "json"}]
    assert json.loads(answer["rows"][0][0]) == element


async def test_a_json_cell_is_json_text_and_one_past_its_bound_is_null() -> None:
    """Fails when a `json` cell holds a string as it is, so it reads as the object its
    text spells, or holds JSON text cut short as if it were whole."""
    spelled = '{"a":1}'
    elements = [{"v": spelled}, {"v": {"a": 1}}, {"v": 3}, {"v": ["x" * 4096]}]
    origin = Origin(lambda request: json_answer(elements))
    columns = [{"name": "j", "path": "$.v", "type": "json"}, {"name": "s", "path": "$.v"}]
    op = http_op("list_items", kind="query", columns=columns, call={"path": ["v1", "items"]})
    op |= {"parameters": _NO_PARAMETERS, "golden": {}}
    _, answer = await Live(origin, [op]).call("list_items", {})
    assert answer["rows"] == [
        [json.dumps(spelled), spelled],
        [spelled, spelled],
        ["3", None],
        [None, None],
    ]
    assert answer["truncated"] is True


async def test_an_answer_past_the_operations_byte_bound_is_cut_off() -> None:
    origin = Origin(lambda request: json_answer({**_ITEM, "state": "x" * 4096}))
    live = Live(origin, [http_op(max_result_bytes=2048)])
    status, answer = await live.call("get_item", {"id": "one"})
    assert (status, answer["status"], answer["reason"], answer["rows"]) == (
        200,
        "cut_off",
        "bytes",
        [],
    )


async def test_rows_are_dropped_from_the_end_to_fit_the_reply_in_the_byte_bound() -> None:
    """The upstream's answer is within the bound, but three columns read each element's
    one long value, so the rows are not."""
    elements = [{"v": "r" * 90, "n": n} for n in range(20)]
    origin = Origin(lambda request: json_answer(elements))
    columns = [{"name": name, "path": "$.v"} for name in ("a", "b", "c")]
    columns.append({"name": "n", "path": "$.n", "type": "integer"})
    op = http_op("list_items", kind="query", call={"path": ["v1", "items"]}, columns=columns)
    op |= {"parameters": _NO_PARAMETERS, "golden": {}, "max_result_bytes": 4096}
    live = Live(origin, [op])
    body = b'{"params":{}}'
    reply = await live.post(live.grant("list_items", body), body)
    answer = reply.json()
    assert answer["status"] == "ok" and answer["truncated"] is True
    assert 0 < len(answer["rows"]) < 20 and len(reply.content) <= 4096
    assert [row[3] for row in answer["rows"]] == list(range(len(answer["rows"])))


async def test_an_upstream_slower_than_the_deadline_is_a_timeout() -> None:
    origin = Origin(_items)
    origin.hangs = True
    limits = ReadLimits(
        concurrent=4, concurrent_per_org=4, timeout_seconds=0.2, content_bytes=2_000_000
    )
    live = Live(origin, [http_op()], limits=limits)
    status, answer = await live.call("get_item", {"id": "one"})
    assert (status, answer) == (504, {"status": "timeout"})


async def test_a_rate_limited_answer_names_its_wait_and_rate_headers_alone() -> None:
    headers = {"retry-after": "30", "x-ratelimit-remaining": "0", "x-internal": "keep-out"}
    origin = Origin(lambda request: json_answer({"error": "slow down"}, 429, **headers))
    live = Live(origin, [http_op()])
    status, answer = await live.call("get_item", {"id": "one"})
    assert (status, answer["status"], answer["retry_after_s"]) == (200, "rate_limited", 30.0)
    assert answer["rate"] == {"retry-after": "30", "x-ratelimit-remaining": "0"}
    origin.answer = lambda request: json_answer(_ITEM, **{"x-ratelimit-remaining": "41"})
    _, answer = await live.call("get_item", {"id": "one"})
    assert answer["rate"] == {"x-ratelimit-remaining": "41"}


async def test_the_upstreams_own_refusals_keep_their_meaning() -> None:
    origin = Origin(lambda request: json_answer({}, 403))
    live = Live(origin, [http_op()])
    assert await live.call("get_item", {"id": "one"}) == (
        403,
        {"status": "denied", "reason": "upstream_access"},
    )
    origin.answer = lambda request: json_answer({}, 401)
    assert await live.call("get_item", {"id": "one"}) == (409, {"status": "reconnect"})
    origin.answer = lambda request: json_answer({}, 500)
    _, answer = await live.call("get_item", {"id": "one"})
    assert (answer["status"], answer["reason"]) == ("unavailable", "upstream_error")
    origin.answer = lambda request: httpx.Response(200, content=b"not json")
    _, answer = await live.call("get_item", {"id": "one"})
    assert (answer["status"], answer["reason"]) == ("unavailable", "upstream_error")


@pytest.mark.parametrize("method", ["initialize", "tools/list", "tools/call"])
async def test_a_tool_servers_own_refusals_keep_their_meaning(method: str) -> None:
    server, calls = _server()
    served = server.answer

    def refusing(status: int) -> Callable[[httpx.Request], httpx.Response]:
        def answer(request: httpx.Request) -> httpx.Response:
            refused = json.loads(request.content)["method"] == method
            return json_answer({}, status) if refused else served(request)

        return answer

    live = Live(server, [_status_op()])
    server.answer = refusing(403)
    assert await live.call("get_status", {"service": "api"}) == (
        403,
        {"status": "denied", "reason": "upstream_access"},
    )
    server.answer = refusing(401)
    assert await live.call("get_status", {"service": "api"}) == (409, {"status": "reconnect"})
    for status in (404, 500):
        server.answer = refusing(status)
        _, answer = await live.call("get_status", {"service": "api"})
        assert (answer["status"], answer["reason"]) == ("unavailable", "upstream_error")
    assert calls.made == []


async def test_a_tool_call_reads_at_most_its_slots_share_of_the_wire_bytes() -> None:
    """A slot's share is 16 MiB over `concurrent`: 64 KiB of 256 slots. A tool listing
    past it calls nothing."""
    bulky = ToolDefinition(
        "bulky", {"type": "object", "description": "d" * 70_000}, {"type": "object"}, True
    )
    server, calls = _server(tool("get_status"), bulky)
    limits = ReadLimits(
        concurrent=256, concurrent_per_org=1, timeout_seconds=5, content_bytes=32_768
    )
    live = Live(server, [_status_op(max_result_bytes=16_384)], limits=limits)
    _, answer = await live.call("get_status", {"service": "api"})
    assert (answer["status"], answer["reason"], answer["rows"]) == ("cut_off", "bytes", [])
    assert calls.made == [] and "tools/call" not in server.methods
    server.tools = [tool("get_status")]
    _, answer = await live.call("get_status", {"service": "api"})
    assert (answer["status"], answer["rows"]) == ("ok", [["operational"]])


async def test_a_bearer_service_record_sends_its_token_to_the_origin_alone() -> None:
    origin = Origin(_items)
    live = Live(origin, [http_op()], bearer_audience="https://pages.example.com/api")
    status, answer = await live.call("get_item", {"id": "one"})
    assert (status, answer["status"]) == (200, "ok")
    (request,) = origin.requests
    assert request.headers["authorization"] == f"Bearer {SERVICE_TOKEN}"
    assert request.headers["host"] == "pages.example.com"
    assert SERVICE_TOKEN not in json.dumps(answer)
    assert all(SERVICE_TOKEN not in str(sent.headers) for sent in live.mount.requests)


@pytest.mark.parametrize(
    "changed",
    [{"state": "revoked"}, {"owner": "alice"}, {"profile_digest": "e" * 64}, {"org": "globex"}],
    ids=["revoked", "person-owned", "other-profile", "other-org"],
)
async def test_a_service_record_for_anything_else_is_denied(changed: dict[str, Any]) -> None:
    origin = Origin(_items)
    live = Live(origin, [http_op()])
    live.service_record(**changed)
    assert await live.call("get_item", {"id": "one"}) == (403, {"status": "denied"})
    assert origin.requests == []


async def test_a_service_operation_without_the_organizations_record_is_denied() -> None:
    origin = Origin(_items)
    live = Live(origin, [http_op()], service_record=False)
    assert await live.call("get_item", {"id": "one"}) == (403, {"status": "denied"})
    assert origin.requests == [] and live.mount.requests == []


async def test_a_record_of_another_kind_than_the_profile_names_is_denied() -> None:
    origin = Origin(_items)
    live = Live(origin, [http_op()], bearer_audience="https://pages.example.com/api")
    live.service_record(auth="anonymous")
    assert await live.call("get_item", {"id": "one"}) == (403, {"status": "denied"})
    anonymous = Live(origin, [http_op()])
    anonymous.service_record(
        auth="bearer",
        audience="https://pages.example.com/api",
        token=SERVICE_TOKEN,
        expires_at=int(time.time()) + 600,
    )
    assert await anonymous.call("get_item", {"id": "one"}) == (403, {"status": "denied"})
    assert origin.requests == []


async def test_an_expired_bearer_asks_for_a_reconnect() -> None:
    origin = Origin(_items)
    live = Live(origin, [http_op()], bearer_audience="https://pages.example.com/api")
    live.service_record(auth="bearer", expires_at=1)
    assert await live.call("get_item", {"id": "one"}) == (409, {"status": "reconnect"})
    assert origin.requests == []


# The headers a profile's service operations send in place of a bearer token, each with
# the token of its own record.
_KEYS = {"X-Api-Key": "tok-api-key-5d21", "X-App-Key": "tok-app-key-8b4e"}


def _headed(origin: Origin, op: dict[str, Any]) -> tuple[Live, dict[str, UUID]]:
    """A companion whose profile sends each of `_KEYS` with the token of its own
    `bearer` record for the organization, and the record of each header by name."""
    records = {name: uuid4() for name in _KEYS}
    live = Live(
        origin,
        [op],
        service_record=False,
        bearer_audience="https://pages.example.com/api",
        service_headers={name: {ORG: str(record)} for name, record in records.items()},
    )
    for name, record in records.items():
        live.service_record("bearer", connection=record, token=_KEYS[name])
    return live, records


def _keys(request: httpx.Request) -> dict[str, str]:
    """The service headers `request` carried, by the name the profile writes."""
    return {name: request.headers.get(name, "") for name in _KEYS}


async def test_service_headers_send_each_records_token_and_no_bearer_over_http() -> None:
    """Fails when a service operation of a profile with service headers sends a bearer
    token, leaves a header out, sends one record's token in another's header, or
    answers a token."""
    origin = Origin(_items)
    live, _ = _headed(origin, http_op())
    status, answer = await live.call("get_item", {"id": "one"})
    assert (status, answer["status"]) == (200, "ok")
    (request,) = origin.requests
    assert _keys(request) == _KEYS and "authorization" not in request.headers
    assert (request.url.host, request.headers["host"]) == (str(PIN), "pages.example.com")
    assert not any(token in json.dumps(answer) for token in _KEYS.values())


async def test_service_headers_go_with_every_message_of_a_tool_call() -> None:
    """Fails when a message of the protocol session, the ones that open it included, is
    sent without the service headers or with a bearer token."""
    server, calls = _server()
    live, _ = _headed(server, _status_op())
    status, answer = await live.call("get_status", {"service": "api"})
    assert (status, answer["rows"]) == (200, [["operational"]])
    assert calls.made == [("get_status", {"service": "api"})]
    assert len(server.requests) == 4
    for request in server.requests:
        assert _keys(request) == _KEYS and "authorization" not in request.headers


@pytest.mark.parametrize(
    ("auth", "changed", "reply"),
    [
        ("bearer", {"expires_at": 1}, (409, {"status": "reconnect"})),
        ("bearer", {"state": "revoked"}, (403, {"status": "denied"})),
        ("bearer", {"org": "globex"}, (403, {"status": "denied"})),
        ("bearer", {"audience": "https://pages.example.com/other"}, (403, {"status": "denied"})),
        ("anonymous", {}, (403, {"status": "denied"})),
    ],
    ids=["expired", "revoked", "other-org", "other-audience", "anonymous"],
)
async def test_one_service_header_record_that_does_not_serve_sends_nothing(
    auth: str, changed: dict[str, Any], reply: tuple[int, dict[str, str]]
) -> None:
    """Fails when a profile with service headers sends the headers whose records serve,
    or any request, while one record is expired or written for anything else."""
    origin = Origin(_items)
    live, records = _headed(origin, http_op())
    live.service_record(auth, connection=records["X-App-Key"], **changed)
    assert await live.call("get_item", {"id": "one"}) == reply
    assert origin.requests == []


async def test_a_service_header_without_the_organizations_record_is_denied() -> None:
    """Fails when a profile with service headers sends the header whose record serves,
    or any request, while another header names no record for the organization."""
    origin = Origin(_items)
    record = uuid4()
    live = Live(
        origin,
        [http_op()],
        service_record=False,
        bearer_audience="https://pages.example.com/api",
        service_headers={"X-Api-Key": {ORG: str(record)}, "X-App-Key": {}},
    )
    live.service_record("bearer", connection=record, token=_KEYS["X-Api-Key"])
    assert await live.call("get_item", {"id": "one"}) == (403, {"status": "denied"})
    assert origin.requests == []


async def test_service_headers_follow_no_redirect_and_are_not_sent_again() -> None:
    """Fails when the service headers reach the place a redirect points to, or a request
    refused with a 401 is sent again with them."""
    origin = Origin(
        lambda request: httpx.Response(302, headers={"location": "https://elsewhere.example.com/"})
    )
    live, _ = _headed(origin, http_op())
    _, answer = await live.call("get_item", {"id": "one"})
    assert (answer["status"], answer["reason"]) == ("unavailable", "upstream_error")
    origin.answer = lambda request: json_answer({}, 401)
    assert await live.call("get_item", {"id": "one"}) == (409, {"status": "reconnect"})
    assert [request.url.host for request in origin.requests] == [str(PIN), str(PIN)]
    assert all(_keys(request) == _KEYS for request in origin.requests)


async def test_a_credential_blocks_http_operation_sends_its_minted_token_and_reads_no_record(
    tmp_path: Path,
) -> None:
    """Fails when a `service` operation of a profile with a client secret block reads a
    record, mints without the client's Basic authorization, sends the origin any token
    but the minted one or the token anywhere else, or mints again while it is fresh."""
    site = Origin(_items)
    minting = _Minting(site, "tok-minted-1", "tok-minted-2")
    live = Live(minting, [http_op()], service_record=False, credential=_secret_block(tmp_path))
    for _ in range(2):
        status, answer = await live.call("get_item", {"id": "one"})
        assert (status, answer["status"]) == (200, "ok")
        assert "tok-minted-1" not in json.dumps(answer)
    assert _bearers(site) == ["tok-minted-1", "tok-minted-1"]
    (mint,) = minting.mints
    assert mint.headers["authorization"] == basic_authorization(_CLIENT, _SECRET)
    assert live.mount.requests == []


async def test_a_credential_blocks_tool_call_sends_its_minted_token_and_reads_no_record(
    tmp_path: Path,
) -> None:
    """Fails when a tool call of a profile with a GitHub App block reads a record, mints
    with anything but the app's assertion, or sends a message of the session without the
    minted token."""
    server, calls = _server()
    minting = _Minting(server, "ghs-minted-1")
    live = Live(minting, [_status_op()], service_record=False, credential=_app_block(tmp_path))
    status, answer = await live.call("get_status", {"service": "api"})
    assert (status, answer["rows"]) == (200, [["operational"]])
    assert set(_bearers(server)) == {"ghs-minted-1"} and "tools/call" in server.methods
    (mint,) = minting.mints
    assert mint.url.path == "/app/installations/4242/access_tokens"
    assertion = mint.headers["authorization"].removeprefix("Bearer ")
    assert jwt.decode(assertion, options={"verify_signature": False})["iss"] == _APP
    assert calls.made == [("get_status", {"service": "api"})] and live.mount.requests == []


async def test_a_minted_token_past_its_life_is_minted_again_and_not_answered_reconnect(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a call after the minted token's life answers `reconnect`, as a service
    record past its expiry does, or sends the expired token, rather than minting again."""
    now = [1000.0]
    monkeypatch.setattr(live_ops, "TokenSource", functools.partial(TokenSource, now=lambda: now[0]))
    site = Origin(_items)
    minting = _Minting(site, "tok-minted-1", "tok-minted-2")
    live = Live(minting, [http_op()], service_record=False, credential=_secret_block(tmp_path))
    assert (await live.call("get_item", {"id": "one"}))[0] == 200
    now[0] += 3600
    status, answer = await live.call("get_item", {"id": "one"})
    assert (status, answer["status"]) == (200, "ok")
    assert _bearers(site) == ["tok-minted-1", "tok-minted-2"] and len(minting.mints) == 2


async def test_an_origin_that_refuses_a_minted_token_is_asked_once_more_with_a_new_one(
    tmp_path: Path,
) -> None:
    """Fails when a 401 to a minted token does not mint once and send the request once
    more with the new token, or when an origin that refuses that one too is asked a third
    time or answers anything but `reconnect`."""
    refused = {"tok-minted-1"}

    def items(request: httpx.Request) -> httpx.Response:
        if request.headers["authorization"].removeprefix("Bearer ") in refused:
            return httpx.Response(401)
        return _items(request)

    site = Origin(items)
    minting = _Minting(site, "tok-minted-1", "tok-minted-2", "tok-minted-3")
    live = Live(minting, [http_op()], service_record=False, credential=_secret_block(tmp_path))
    status, answer = await live.call("get_item", {"id": "one"})
    assert (status, answer["status"]) == (200, "ok") and len(minting.mints) == 2
    refused |= {"tok-minted-2", "tok-minted-3"}
    assert await live.call("get_item", {"id": "one"}) == (409, {"status": "reconnect"})
    assert _bearers(site) == ["tok-minted-1", "tok-minted-2", "tok-minted-2", "tok-minted-3"]
    assert len(minting.mints) == 3


async def test_an_operation_that_sends_no_credential_reads_no_record() -> None:
    origin = Origin(_items)
    live = Live(origin, [http_op(credential_mode="none")], service_record=False)
    status, answer = await live.call("get_item", {"id": "one"})
    assert (status, answer["status"]) == (200, "ok")
    (request,) = origin.requests
    assert "authorization" not in request.headers
    assert live.mount.requests == []


async def test_a_persons_operation_sends_their_own_current_account() -> None:
    origin = Origin(_items)
    live = Live(origin, [http_op(credential_mode="connected")], service_record=False)
    account = live.connect()
    status, answer = await live.call("get_item", {"id": "one"}, account=account)
    assert (status, answer["status"]) == (200, "ok")
    assert origin.requests[0].headers["authorization"] == f"Bearer {PERSON_TOKEN}"
    stale = live.connect("bob", versions=2)
    assert await live.call("get_item", {"id": "one"}, account=stale) == (
        403,
        {"status": "denied"},
    )
    assert len(origin.requests) == 1


async def test_the_organizations_slots_bound_the_calls_in_flight() -> None:
    gate = asyncio.Event()

    class Held(Origin):
        async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
            self.requests.append(request)
            await gate.wait()
            return _items(request)

    origin = Held(_items)
    limits = ReadLimits(
        concurrent=4, concurrent_per_org=2, timeout_seconds=5, content_bytes=2_000_000
    )
    live = Live(origin, [http_op(credential_mode="none")], limits=limits, service_record=False)
    calls = [asyncio.create_task(live.call("get_item", {"id": "one"})) for _ in range(3)]
    done, _ = await asyncio.wait(calls, timeout=5, return_when=asyncio.FIRST_COMPLETED)
    assert [call.result() for call in done] == [(429, {"status": "overloaded"})]
    gate.set()
    statuses = sorted(status for status, _ in await asyncio.gather(*calls))
    assert statuses == [200, 200, 429]


async def test_a_call_leaves_no_log_record_and_no_file(
    caplog: pytest.LogCaptureFixture, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    canary = "canary-7d1f30"
    monkeypatch.chdir(tmp_path)
    caplog.set_level(logging.DEBUG)
    origin = Origin(lambda request: json_answer({**_ITEM, "state": canary}))
    live = Live(origin, [http_op()], bearer_audience="https://pages.example.com/api")
    _, answer = await live.call("get_item", {"id": canary})
    assert answer["rows"][0][1] == canary
    origin.answer = lambda request: json_answer({"error": canary}, 500)
    await live.call("get_item", {"id": canary})

    def unreachable(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError(canary)

    origin.answer = unreachable
    await live.call("get_item", {"id": canary})
    for record in caplog.records:
        assert canary not in record.getMessage() and SERVICE_TOKEN not in record.getMessage()
    # The worker's own loggers write nothing; what remains is the HTTP client's line for
    # each credential lookup and for the test's own request.
    assert [r for r in caplog.records if r.name.startswith("loom_source_worker")] == []
    assert os.listdir(tmp_path) == []


async def test_the_route_is_absent_without_live_profiles() -> None:
    from loom_source_worker.http_service import create_app

    live = Live(Origin(_items), [http_op()])
    app = create_app(live.reads)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(base_url="http://worker.test", transport=transport) as loom:
        reply = await loom.post("/v1/live-op", content=b"{}")
    assert reply.status_code == 404

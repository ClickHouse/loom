"""One idempotency key replays across transports.

Hashing the raw HTTP body and MCP's `{"tool", "arguments"}` separately would
give a client that retries over the other transport with the same key a 409
conflict instead of its stored answer. Both hash the op's validated input
(`idempotency.request_hash`); the key is already scoped to (org, subject, op).
"""

from __future__ import annotations

import asyncio
import json
from dataclasses import replace
from datetime import datetime
from types import SimpleNamespace
from typing import Annotated, Any
from unittest.mock import AsyncMock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import BaseModel

import server.auth.bearer as bearer_mod
import server.core.idempotency as idempotency
import server.transport.mcp_call as mcp_call
import server.transport.mcp_outcome as mcp_outcome
from server.auth.jwt import AuthInfo, TokenError
from server.observability import degradations
from server.operations.base import Operation, Role
from server.operations.payloads import Payload
from server.settings import settings
from server.settings.catalog import OP_BUDGETS_P99_MS

TOOL = "loom_test_idem_across"


class _In(BaseModel):
    org: str
    namespace: str
    agent: str = "-"
    text: str = ""
    run_id: str = "-"


class _Out(BaseModel):
    calls: int = 0


@pytest.fixture
def env(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    import server.code.app.member_writes as member_writes
    from server.transport import http as http_mod

    ran: list[str] = []
    rows: dict[str, tuple[str, Any]] = {}
    stored_headers: dict[str, dict[str, str]] = {}
    store = idempotency.store

    async def _handler(inp: Any) -> _Out:
        if inp.text == "degraded":
            degradations.partial("rerank", "input_order_kept", "ReadTimeout")
        ran.append(inp.text)
        return _Out(calls=len(ran))

    op = Operation(
        name="test.idem_across",
        input_model=_In,
        output_model=_Out,
        handler=_handler,
        idempotent=True,
        required_role=Role.VIEWER,
        writes=True,
    )

    running: set[str] = set()
    checked: list[str] = []

    async def _check(key: str, body_hash: str) -> idempotency.CacheResult:
        checked.append(key)
        if key in running:
            return idempotency.CacheResult(hit=None, conflict=True, in_progress=True)
        row = rows.get(key)
        if row is None:
            return idempotency.CacheResult(hit=None, conflict=False)
        if row[0] != body_hash:
            return idempotency.CacheResult(hit=None, conflict=True)
        return idempotency.CacheResult(
            hit=idempotency.CacheHit(
                status_code=200, body=row[1], headers=stored_headers.get(key, {})
            ),
            conflict=False,
        )

    owners: list[tuple[str, str, str]] = []

    async def _store(idempotency_key: str, body_hash: str, **kw: Any) -> None:
        rows[idempotency_key] = (body_hash, kw["response_body"])
        stored_headers[idempotency_key] = dict(kw.get("response_headers") or {})
        owners.append((idempotency_key, kw["org"], kw["subject"]))

    async def _noop(*_a: Any, **_k: Any) -> None:
        return None

    alice = AuthInfo(
        subject="alice", org="o", namespaces=("n",), roles=(Role.VIEWER,), is_service_account=True
    )

    def _verify(token: str) -> AuthInfo:
        if token != "alice":
            raise TokenError("bad token")
        return alice

    async def _no_defaults(auth: Any, client_name: str | None = None) -> None:
        return None

    monkeypatch.setattr(idempotency, "check", _check)
    monkeypatch.setattr(idempotency, "store", _store)
    from server.core import ratelimit

    limiter = ratelimit.Limiter()
    monkeypatch.setattr(ratelimit, "get_limiter", lambda: limiter)
    monkeypatch.setattr(member_writes, "authorize_op", _noop)
    monkeypatch.setattr("server.transport.gates._admitted", _noop)
    monkeypatch.setattr("server.auth.personal_namespace.ensure_personal_namespace_cached", _noop)
    monkeypatch.setattr(settings, "auth_required", True)
    monkeypatch.setattr(type(settings), "auth_actually_required", lambda self: True)
    monkeypatch.setattr(http_mod, "ALL_OPERATIONS", [op])
    monkeypatch.setitem(OP_BUDGETS_P99_MS, op.name, 10_000)  # a probe op's budget
    monkeypatch.setattr(bearer_mod, "authenticate_token", AsyncMock(side_effect=_verify))
    monkeypatch.setattr(http_mod, "_emit_event", lambda *a, **k: None)
    monkeypatch.setitem(mcp_call.TOOLS_BY_NAME, TOOL, op)
    monkeypatch.setattr(mcp_call, "_caller_defaults", _no_defaults)
    monkeypatch.setattr(mcp_call, "_emit_mcp_event", lambda *a, **k: None)
    monkeypatch.setattr(mcp_outcome, "_emit_mcp_event", lambda *a, **k: None)
    app = FastAPI()
    app.include_router(http_mod.build_router())
    return {
        "http": TestClient(app),
        "ran": ran,
        "alice": alice,
        "owners": owners,
        "running": running,
        "checked": checked,
        "rows": rows,
        "headers": stored_headers,
        "store": store,
    }


BODY = {"org": "o", "namespace": "n", "agent": "a", "text": "hi"}


@pytest.mark.parametrize("first_transport", ["http", "mcp"])
@pytest.mark.parametrize("retry_transport", ["http", "mcp"])
def test_replay_feedback_belongs_to_receiving_request(
    env, monkeypatch, first_transport, retry_transport
):
    from server.operations.registry import OPERATIONS_BY_NAME
    from server.transport import http as http_mod

    class Output(BaseModel):
        calls: int
        ignored_args: list[str]

    async def handler(inp):
        env["ran"].append(inp.text)
        return Output(calls=len(env["ran"]), ignored_args=["handler_field"])

    op = replace(mcp_call.TOOLS_BY_NAME[TOOL], output_model=Output, handler=handler)
    monkeypatch.setitem(mcp_call.TOOLS_BY_NAME, TOOL, op)
    monkeypatch.setitem(OPERATIONS_BY_NAME, op.name, op)
    monkeypatch.setattr(http_mod, "ALL_OPERATIONS", [op])
    app = FastAPI()
    app.include_router(http_mod.build_router())
    env["http"] = TestClient(app)

    def call(transport, extra):
        body = {**BODY, **extra, "explain": True}
        if transport == "http":
            response = _http(env, body, "feedback")
            assert response.status_code == 200, response.text
            assert response.headers["X-Loom-Ignored-Args"] == (
                "handler_field" + ("," + next(iter(extra)) if extra else "")
            )
            return response.json()
        response = _mcp(env, body, "feedback")
        assert response["isError"] is False
        return response["structuredContent"]

    first = call(first_transport, {"zzzz": 1})
    assert first["ignored_args"] == ["handler_field", "zzzz"]
    replay = call(retry_transport, {"qqqq": 2})
    assert replay["ignored_args"] == ["handler_field", "qqqq"]
    clean = call(retry_transport, {})
    assert clean["ignored_args"] == ["handler_field"]
    assert clean["calls"] == replay["calls"] == first["calls"] == 1
    assert env["ran"] == [BODY["text"]]


def _install(env: dict[str, Any], monkeypatch: pytest.MonkeyPatch, op: Operation) -> None:
    from server.operations.registry import OPERATIONS_BY_NAME
    from server.transport import http as http_mod

    monkeypatch.setitem(mcp_call.TOOLS_BY_NAME, TOOL, op)
    monkeypatch.setitem(OPERATIONS_BY_NAME, op.name, op)
    monkeypatch.setattr(http_mod, "ALL_OPERATIONS", [op])
    app = FastAPI()
    app.include_router(http_mod.build_router())
    env["http"] = TestClient(app)


class _ReceiptOut(BaseModel):
    calls: int
    version: int
    value: Payload[Any]
    recipe: str = "server diagnostics"
    updated_at: datetime | None = datetime(1970, 1, 1)
    ignored_args: list[str] = []


@pytest.mark.parametrize("first_transport", ["http", "mcp"])
def test_the_stored_receipt_is_the_first_answer_normalized(env, monkeypatch, first_transport):
    """A preceding HTTP build replays the stored body unchanged, so the cache
    keeps the first answer whole (the arguments it named included) and
    normalized (epoch dates null, caller values and version precision kept)."""
    payload = {"recipe": "", "created_at": "1970-01-01", "null": None, "integer": 2**60}

    async def handler(inp):
        env["ran"].append(inp.text)
        return _ReceiptOut(
            calls=1, version=2**60 + 1, value=payload, ignored_args=["handler_field"]
        )

    op = replace(mcp_call.TOOLS_BY_NAME[TOOL], output_model=_ReceiptOut, handler=handler)
    _install(env, monkeypatch, op)

    body = {**BODY, "zzzz": 1}
    if first_transport == "http":
        assert _http(env, body, "receipt").status_code == 200
    else:
        assert _mcp(env, {**body, "explain": True}, "receipt")["isError"] is False
    key = idempotency.scoped_key("receipt", org="o", subject="alice", operation=op.name)
    _hash, receipt = env["rows"][key]
    # What the preceding HTTP replay returns unchanged.
    assert receipt["ignored_args"] == ["handler_field", "zzzz"]
    assert receipt["updated_at"] is None
    assert receipt["value"] == payload
    assert receipt["recipe"] == "server diagnostics"
    assert receipt["version"] == (str(2**60 + 1) if first_transport == "mcp" else 2**60 + 1)
    assert env["ran"] == [BODY["text"]]


@pytest.mark.parametrize("retry_transport", ["http", "mcp"])
def test_a_replay_keeps_only_the_receipts_explicit_handler_owned_feedback(
    env, monkeypatch, retry_transport
):
    """The receipt names the first request's unknown argument; a retry of another
    request must not repeat it. What the handler owns is what the receipt says,
    never which stored names happen to match the retry."""
    from server.transport.idempotency_receipt import HANDLER_IGNORED_ARGS_HEADER

    class Output(BaseModel):
        calls: int
        ignored_args: list[str]

    async def handler(inp):  # the replay must not run it
        raise AssertionError("the handler must not run")

    op = replace(mcp_call.TOOLS_BY_NAME[TOOL], output_model=Output, handler=handler)
    _install(env, monkeypatch, op)
    key = idempotency.scoped_key("owner", org="o", subject="alice", operation=op.name)
    env["rows"][key] = (
        idempotency.request_hash(_In(**BODY)),
        {
            "calls": 1,
            "ignored_args": ["handler_field", "zzzz"],
            "did_you_mean": {"zzzz": "text"},
        },
    )
    env["headers"][key] = {HANDLER_IGNORED_ARGS_HEADER: "handler_field"}
    if retry_transport == "http":
        response = _http(env, {**BODY, "qqqq": 2}, "owner")
        assert response.status_code == 200
        assert response.headers["X-Loom-Ignored-Args"] == "handler_field,qqqq"
        assert HANDLER_IGNORED_ARGS_HEADER not in response.headers
        body = response.json()
    else:
        body = _mcp(env, {**BODY, "qqqq": 2}, "owner")["structuredContent"]
    assert body["ignored_args"] == ["handler_field", "qqqq"]
    assert "did_you_mean" not in body


@pytest.mark.parametrize("retry_transport", ["http", "mcp"])
def test_a_receipt_without_an_owner_record_keeps_all_its_names(env, monkeypatch, retry_transport):
    """An unmarked HTTP receipt cannot distinguish handler and request feedback."""

    class Output(BaseModel):
        calls: int
        ignored_args: list[str]

    async def handler(inp):  # the replay must not run it
        raise AssertionError("the handler must not run")

    op = replace(mcp_call.TOOLS_BY_NAME[TOOL], output_model=Output, handler=handler)
    _install(env, monkeypatch, op)
    key = idempotency.scoped_key("legacy", org="o", subject="alice", operation=op.name)
    env["rows"][key] = (
        idempotency.request_hash(_In(**BODY)),
        {"calls": 1, "ignored_args": ["handler_field", "zzzz"]},
    )
    if retry_transport == "http":
        body = _http(env, {**BODY, "qqqq": 2}, "legacy").json()
    else:
        body = _mcp(env, {**BODY, "qqqq": 2}, "legacy")["structuredContent"]
    assert body["ignored_args"] == ["handler_field", "zzzz", "qqqq"]


class _BigOut(BaseModel):
    calls: int
    version: int
    value: Payload[Any]
    recipe: str = "server diagnostics"
    updated_at: datetime | None = datetime(1970, 1, 1)


@pytest.mark.parametrize("first_transport", ["http", "mcp"])
def test_new_writer_replays_normalized_full_body_through_old_http_reader(
    env, monkeypatch, first_transport
):
    from server.operations.registry import OPERATIONS_BY_NAME
    from server.transport import http as http_mod

    payload = {"recipe": "", "created_at": "1970-01-01", "null": None, "integer": 2**60}

    async def handler(inp):
        env["ran"].append(inp.text)
        return _BigOut(calls=1, version=1, value=payload)

    op = replace(mcp_call.TOOLS_BY_NAME[TOOL], output_model=_BigOut, handler=handler)
    monkeypatch.setitem(mcp_call.TOOLS_BY_NAME, TOOL, op)
    monkeypatch.setitem(OPERATIONS_BY_NAME, op.name, op)
    monkeypatch.setattr(http_mod, "ALL_OPERATIONS", [op])
    app = FastAPI()
    app.include_router(http_mod.build_router())
    env["http"] = TestClient(app)
    if first_transport == "http":
        first = _http(env, BODY, "old-http").json()
    else:
        first = _mcp(env, {**BODY, "explain": True}, "old-http")["structuredContent"]
    assert first["updated_at"] is None

    # The preceding HTTP build returns the stored body without conversion.
    monkeypatch.setattr(http_mod, "arg_response_body", lambda op, args, result: result)
    replay = _http(env, BODY, "old-http")
    assert replay.status_code == 200
    assert replay.headers["X-Idempotent-Replay"] == "true"
    assert replay.json() == {
        "calls": 1,
        "version": 1,
        "value": payload,
        "recipe": "server diagnostics",
        "updated_at": None,
    }
    assert env["ran"] == [BODY["text"]]


@pytest.mark.parametrize(
    "items",
    [
        [{"recipe": {"created_at": "1970-01-01", "integer": 2**60, "empty": None}}],
        {"body_truncated": {"recipe": "", "empty": {}, "integer": 2**60}},
        "scalar",
    ],
)
def test_mcp_renders_annotated_union_containers_without_shaping_payloads(env, monkeypatch, items):
    from server.operations.registry import OPERATIONS_BY_NAME

    class Output(BaseModel):
        items: list[Annotated[dict[str, Payload[Any]], "plain"]] | dict[str, Payload[Any]] | str
        recipe: str = "server diagnostics"

    async def handler(inp):
        return Output(items=items)

    op = replace(mcp_call.TOOLS_BY_NAME[TOOL], output_model=Output, handler=handler)
    monkeypatch.setitem(mcp_call.TOOLS_BY_NAME, TOOL, op)
    monkeypatch.setitem(OPERATIONS_BY_NAME, op.name, op)
    result = _mcp(env, BODY, "containers")
    assert result["isError"] is False
    assert result["structuredContent"] == {"items": items}
    assert json.loads(result["content"][0]["text"]) == {"items": items}


@pytest.mark.parametrize("explain", [False, True])
def test_mcp_replay_normalizes_preceding_cache_before_lean_shaping(env, monkeypatch, explain):
    from server.operations.registry import OPERATIONS_BY_NAME

    payload = {"created_at": "1970-01-01", "recipe": "", "integer": 2**60}

    async def handler(inp):
        env["ran"].append(inp.text)
        return _BigOut(calls=1, version=2**60 + 1, value=payload)

    op = replace(mcp_call.TOOLS_BY_NAME[TOOL], output_model=_BigOut, handler=handler)
    monkeypatch.setitem(mcp_call.TOOLS_BY_NAME, TOOL, op)
    monkeypatch.setitem(OPERATIONS_BY_NAME, op.name, op)
    body = {**BODY, "explain": explain}
    first = _mcp(env, body, "preceding-cache")
    key = idempotency.scoped_key("preceding-cache", org="o", subject="alice", operation=op.name)
    body_hash, cached = env["rows"][key]
    env["rows"][key] = (body_hash, {**cached, "updated_at": "1970-01-01T00:00:00"})
    replay = _mcp(env, body, "preceding-cache")
    assert replay["_meta"]["idempotentReplay"] is True
    assert replay["structuredContent"] == first["structuredContent"]
    assert json.loads(replay["content"][0]["text"]) == first["structuredContent"]
    assert replay["structuredContent"]["value"] == payload
    assert replay["structuredContent"]["version"] == str(2**60 + 1)
    if explain:
        assert replay["structuredContent"]["updated_at"] is None
    else:
        assert "updated_at" not in replay["structuredContent"]
    assert env["ran"] == [BODY["text"]]


@pytest.mark.parametrize("version", [2**53 - 1, 2**53, 2**60 + 1, -(2**60 + 1)])
def test_mcp_cache_keeps_version_precision_with_a_reader_without_bigint_encoding(
    env, monkeypatch, version
):
    from server.transport.lean_results import mcp_op_result

    payload = {"integer": 2**60 + 1, "string": str(2**60 + 1)}

    async def handler(inp):
        env["ran"].append(inp.text)
        return _BigOut(calls=1, version=version, value=payload)

    op = replace(mcp_call.TOOLS_BY_NAME[TOOL], output_model=_BigOut, handler=handler)
    monkeypatch.setitem(mcp_call.TOOLS_BY_NAME, TOOL, op)

    async def insert(table, rows):
        assert table == "loom.idempotency"
        for row in rows:
            env["rows"][row["idempotency_key"]] = (
                row["body_hash"],
                json.loads(row["response_body"]),
            )

    monkeypatch.setattr(idempotency, "get_client", lambda: SimpleNamespace(insert=insert))
    monkeypatch.setattr(idempotency.pg, "enabled", lambda: False)
    monkeypatch.setattr(idempotency, "store", env["store"])
    first = _mcp(env, BODY, "mixed")

    # The preceding build passes the cached body straight to mcp_op_result.
    def preceding_reader(call, result, hint=None, *, toolset=None):
        return mcp_op_result(call.op.name, result, call.arguments, hint)

    monkeypatch.setattr(mcp_outcome, "_result_body", preceding_reader)
    replay = _mcp(env, BODY, "mixed")
    expected = str(version) if abs(version) > 2**53 - 1 else version
    assert replay["_meta"]["idempotentReplay"] is True
    assert first["structuredContent"]["version"] == expected
    assert replay["structuredContent"]["version"] == expected
    assert json.loads(replay["content"][0]["text"]) == replay["structuredContent"]
    assert replay["structuredContent"]["value"] == payload
    assert env["ran"] == [BODY["text"]]


@pytest.mark.parametrize("transport", ["http", "mcp"])
def test_a_stored_mcp_integer_is_encoded_for_the_receiving_transport(env, monkeypatch, transport):
    from server.operations.registry import OPERATIONS_BY_NAME
    from server.transport import http as http_mod

    op = replace(mcp_call.TOOLS_BY_NAME[TOOL], output_model=_BigOut)
    monkeypatch.setitem(mcp_call.TOOLS_BY_NAME, TOOL, op)
    monkeypatch.setitem(OPERATIONS_BY_NAME, op.name, op)
    monkeypatch.setattr(http_mod, "ALL_OPERATIONS", [op])
    app = FastAPI()
    app.include_router(http_mod.build_router())
    env["http"] = TestClient(app)
    payload = {"integer": str(2**60), "nested": {"integer": 2**60}}
    key = idempotency.scoped_key("stored", org="o", subject="alice", operation=op.name)
    env["rows"][key] = (
        idempotency.request_hash(_In(**BODY)),
        {"calls": 1, "version": str(2**60), "value": payload, "mirrored": True},
    )
    if transport == "http":
        response = _http(env, BODY, "stored")
        assert response.headers["X-Idempotent-Replay"] == "true"
        body = response.json()
    else:
        response = _mcp(env, BODY, "stored")
        assert response["_meta"]["idempotentReplay"]
        body = response["structuredContent"]
        assert json.loads(response["content"][0]["text"]) == body
    assert body["version"] == (2**60 if transport == "http" else str(2**60))
    assert body["value"] == payload
    assert body["mirrored"] is True
    assert env["ran"] == []


@pytest.mark.parametrize("first_transport", ["http", "mcp"])
@pytest.mark.parametrize("retry_transport", ["http", "mcp"])
@pytest.mark.parametrize("explain", [False, True])
def test_replay_uses_the_receiving_transports_encoding(
    env, monkeypatch, first_transport, retry_transport, explain
):
    from server.operations.registry import OPERATIONS_BY_NAME
    from server.transport import http as http_mod

    payload = {
        "recipe": "retained",
        "created_at": "1970-01-01",
        "empty": {},
        "null": None,
        "integer": 2**60,
    }

    async def handler(inp):
        env["ran"].append(inp.text)
        return _BigOut(calls=len(env["ran"]), version=2**60, value=payload)

    op = replace(mcp_call.TOOLS_BY_NAME[TOOL], output_model=_BigOut, handler=handler)
    monkeypatch.setitem(mcp_call.TOOLS_BY_NAME, TOOL, op)
    monkeypatch.setitem(OPERATIONS_BY_NAME, op.name, op)
    monkeypatch.setattr(http_mod, "ALL_OPERATIONS", [op])
    app = FastAPI()
    app.include_router(http_mod.build_router())
    env["http"] = TestClient(app)
    body = {**BODY, "explain": explain}

    def call(transport, key):
        if transport == "http":
            response = _http(env, body, key)
            assert response.status_code == 200
            return response.json(), response.headers.get("X-Idempotent-Replay") == "true"
        response = _mcp(env, body, key)
        assert response["isError"] is False
        assert json.loads(response["content"][0]["text"]) == response["structuredContent"]
        return response["structuredContent"], response.get("_meta", {}).get("idempotentReplay")

    first, _ = call(first_transport, "cross")
    cached_key = idempotency.scoped_key("cross", org="o", subject="alice", operation=op.name)
    cached = env["rows"][cached_key][1]
    assert cached["version"] == (str(2**60) if first_transport == "mcp" else 2**60)
    assert cached["updated_at"] is None
    assert cached["recipe"] == "server diagnostics"
    assert cached["value"] == payload
    replay, hit = call(retry_transport, "cross")
    assert hit
    assert first["calls"] == replay["calls"] == 1
    assert len(env["ran"]) == 1
    fresh, _ = call(retry_transport, "fresh")
    assert fresh["calls"] == 2
    expected_version = str(2**60) if retry_transport == "mcp" else 2**60
    assert replay["version"] == fresh["version"] == expected_version
    assert replay["value"] == fresh["value"] == payload
    for answer in (replay, fresh):
        if retry_transport == "mcp" and not explain:
            assert "updated_at" not in answer
            assert "recipe" not in answer
        else:
            assert answer["updated_at"] is None
            assert answer["recipe"] == "server diagnostics"


def _http(env: dict[str, Any], body: dict[str, Any], key: str) -> Any:
    return env["http"].post(
        "/v1/test.idem_across",
        json=body,
        headers={"Authorization": "Bearer alice", "Idempotency-Key": key},
    )


def _mcp(env: dict[str, Any], body: dict[str, Any], key: str) -> dict[str, Any]:
    params = {"name": TOOL, "arguments": {**body, "_idempotency_key": key}}
    return asyncio.run(mcp_call._call_tool(1, params, auth=env["alice"]))["result"]


def test_a_replay_carries_the_degraded_its_first_answer_named(env: dict[str, Any]) -> None:
    """The stored answer names its fallbacks; a retry serves them on both transports,
    though nothing degraded on the retry itself."""
    body = {**BODY, "text": "degraded"}
    first = _mcp(env, body, "k-degraded")["structuredContent"]
    again = _mcp(env, body, "k-degraded")
    over_http = _http(env, body, "k-degraded").json()
    assert again["_meta"]["idempotentReplay"] is True
    for out in (first, again["structuredContent"], over_http):
        assert out["degraded"] == ["rerank: input_order_kept (ReadTimeout)"]
    assert env["ran"] == ["degraded"]


def test_an_http_key_replays_over_mcp(env: dict[str, Any]) -> None:
    assert _http(env, BODY, "k1").status_code == 200
    out = _mcp(env, BODY, "k1")
    assert out["isError"] is False and out.get("_meta", {}).get("idempotentReplay") is True
    assert env["ran"] == ["hi"]


def test_an_mcp_key_replays_over_http(env: dict[str, Any]) -> None:
    assert _mcp(env, BODY, "k2")["isError"] is False
    r = _http(env, BODY, "k2")
    assert r.status_code == 200 and r.headers.get("X-Idempotent-Replay") == "true"
    assert env["ran"] == ["hi"]


def test_a_different_body_is_still_a_conflict_across_transports(env: dict[str, Any]) -> None:
    assert _http(env, BODY, "k3").status_code == 200
    out = _mcp(env, {**BODY, "text": "other"}, "k3")
    assert out["isError"] is True and out["structuredContent"]["code"] == "IDEMPOTENT_CONFLICT"


def test_the_hash_is_the_validated_input_and_ignores_a_stamped_run() -> None:
    a = _In(org="o", namespace="n", text="hi")
    b = _In(org="o", namespace="n", text="hi", run_id="run-session-9")
    assert idempotency.request_hash(a) == idempotency.request_hash(b, unset=("run_id",))
    assert idempotency.request_hash(a) != idempotency.request_hash(b)


def test_both_transports_stamp_the_same_key_and_owner(env: dict[str, Any]) -> None:
    """The row erasure deletes by org and subject is the one a replay reads:
    one scoped key per request whichever transport stored it."""
    assert _http(env, BODY, "k4").status_code == 200
    assert _mcp(env, {**BODY, "text": "mcp"}, "k5")["isError"] is False
    want = [
        (
            idempotency.scoped_key(k, org="o", subject="alice", operation="test.idem_across"),
            "o",
            "alice",
        )
        for k in ("k4", "k5")
    ]
    assert env["owners"] == want


def test_a_key_still_running_is_a_retryable_answer_on_both_transports(
    env: dict[str, Any],
) -> None:
    """A client that timed out and retries with its key waits for the first
    answer instead of failing as if it had sent another body."""
    env["running"].add(
        idempotency.scoped_key("k5", org="o", subject="alice", operation="test.idem_across")
    )
    r = _http(env, BODY, "k5")
    assert r.status_code == 503 and r.headers["Retry-After"] == "1"
    assert r.json()["detail"]["code"] == "IDEMPOTENT_IN_PROGRESS"
    out = _mcp(env, BODY, "k5")
    assert out["isError"] is True
    assert out["structuredContent"]["code"] == "IDEMPOTENT_IN_PROGRESS"
    assert out["structuredContent"]["retry_after_s"] == 1
    assert env["ran"] == []


def test_a_read_only_op_keeps_no_replay(
    env: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """No lookup and no in-progress claim: a read's retry just reads again."""
    monkeypatch.setattr(Operation, "read_only", property(lambda op: True))
    assert _http(env, BODY, "k6").status_code == 200
    assert _mcp(env, BODY, "k6")["isError"] is False
    assert env["checked"] == [] and env["owners"] == []
    assert env["ran"] == ["hi", "hi"]


def test_a_replay_is_ledgered_with_the_time_its_lookup_took(
    env: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Not 0 ms: a replay's latency is among the SLI's successful ones."""
    import time

    from server.transport import http as http_mod

    check = idempotency.check

    async def _slow_check(key: str, body_hash: str) -> idempotency.CacheResult:
        await asyncio.sleep(0.02)
        return await check(key, body_hash)

    latencies: list[int] = []
    monkeypatch.setattr(idempotency, "check", _slow_check)
    monkeypatch.setattr(
        http_mod, "_emit_event", lambda op, rid, body, ms, **k: latencies.append(ms)
    )
    monkeypatch.setattr(
        mcp_call, "_emit_mcp_event", lambda name, args, ms, **k: latencies.append(ms)
    )
    start = time.perf_counter()
    assert _http(env, BODY, "k-latency").status_code == 200
    latencies.clear()  # the first call ran its handler
    assert _http(env, BODY, "k-latency").headers.get("X-Idempotent-Replay") == "true"
    assert _mcp(env, BODY, "k-latency")["_meta"]["idempotentReplay"] is True
    assert len(latencies) == 2 and all(
        20 <= ms <= (time.perf_counter() - start) * 1000 for ms in latencies
    )

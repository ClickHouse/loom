"""Loom's channel to a source worker's live operation route: the grant it signs, the body
it sends, and the replies it accepts, against the worker's own route in this process
(`tests/fixtures/live/companion.py`) and against a scripted one."""

from __future__ import annotations

import hashlib
import json
import ssl
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import httpx
import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from server.knowledge.app.mcp_worker_read import (
    _CLOCK_SKEW_S,
    LiveOpScope,
    WorkerAccountScope,
    WorkerReadChannel,
    WorkerReadRefused,
)
from server.live.domain.mapped import op_sha256
from tests.fixtures.live.companion import ACCOUNT_AUDIENCE, Companion
from tests.fixtures.live.companion import companion as companion  # the fixture

_ORG = "acme"
# The digest vector the source worker's own tests read.
_VECTOR = Path(__file__).parents[2] / "source_worker/tests/fixtures/live_op_digest.json"
_PARAMETERS = {
    "type": "object",
    "properties": {
        "id": {"type": "string", "maxLength": 64},
        "verbose": {"type": "boolean"},
    },
    "required": ["id"],
    "additionalProperties": False,
}


def _op(**keys: Any) -> dict[str, Any]:
    op: dict[str, Any] = {
        "name": "service_status",
        "description": "The state of one service.",
        "kind": "get",
        "call": {
            "path": ["v1", "services", {"$param": "id"}],
            "query": {"verbose": {"$param": "verbose"}},
        },
        "parameters": _PARAMETERS,
        "golden": {"id": "api"},
        "columns": [
            {"name": "state", "path": "$.state"},
            {"name": "incidents", "path": "$.incidents", "type": "integer"},
        ],
    }
    return op | keys


async def _always() -> bool:
    return True


async def _never() -> bool:
    return False


def _scope(
    companion: Companion, digest: str, written: dict[str, Any], **fields: Any
) -> LiveOpScope:
    values: dict[str, Any] = {
        "worker_id": companion.worker_id,
        "org": _ORG,
        "namespace": "ops",
        "registration_id": uuid4(),
        "profile_digest": digest,
        "requester": "alice",
        "op": written["name"],
        "op_sha256": op_sha256(written),
        "credential_mode": written.get("credential_mode", "service"),
    }
    return LiveOpScope(**(values | fields))


async def test_a_live_operation_runs_on_the_worker_as_loom_approved_it(
    companion: Companion,
) -> None:
    op = _op()
    profile = companion.profile_for(_ORG, [op])
    companion.add_profile(profile)
    companion.http["/v1/services/api"] = {"state": "degraded", "incidents": 2}
    channel = companion.channel()
    reply = await channel.live_op(
        _scope(companion, profile.digest, op),
        {"id": "api", "verbose": False},
        require_current=_always,
    )
    assert (reply.status, reply.rows, reply.truncated) == ("ok", [["degraded", 2]], False)
    assert [(column.name, column.type) for column in reply.columns] == [
        ("state", "string"),
        ("incidents", "integer"),
    ]
    (request,) = companion.requests
    assert request.url.raw_path == b"/v1/services/api?verbose=false"
    assert "authorization" not in request.headers


async def test_the_workers_refusals_come_back_as_their_statuses(companion: Companion) -> None:
    op = _op()
    profile = companion.profile_for(_ORG, [op])
    companion.add_profile(profile)
    channel = companion.channel()
    scope = _scope(companion, profile.digest, op)
    changed = await channel.live_op(
        _scope(companion, profile.digest, op, op_sha256="0" * 64),
        {"id": "api"},
        require_current=_always,
    )
    assert (changed.status, changed.reason) == ("refused", "mapping_changed")
    invalid = await channel.live_op(scope, {"id": "../admin"}, require_current=_always)
    assert (invalid.status, invalid.reason, invalid.parameter) == ("refused", "param_invalid", "id")
    assert companion.requests == []
    with pytest.raises(WorkerReadRefused, match="denied"):
        await channel.live_op(
            _scope(companion, profile.digest, op, op="other_op"), {}, require_current=_always
        )
    with pytest.raises(WorkerReadRefused, match="denied"):
        await channel.live_op(
            _scope(companion, profile.digest, op, credential_mode="none"),
            {"id": "api"},
            require_current=_always,
        )
    companion.http["/v1/services/api"] = httpx.Response(429, headers={"retry-after": "30"})
    limited = await channel.live_op(scope, {"id": "api"}, require_current=_always)
    assert (limited.status, limited.retry_after_s, limited.rate) == (
        "rate_limited",
        30.0,
        {"retry-after": "30"},
    )


async def test_a_tool_operation_calls_the_reviewed_tool_alone(companion: Companion) -> None:
    from loom_source_worker.mapping import definition_digest
    from loom_source_worker.sync_types import ToolDefinition

    schema = {"type": "object", "properties": {"service": {"type": "string"}}}
    for name in ("get_status", "remove_all"):
        companion.tools[name] = {
            "name": name,
            "inputSchema": schema,
            "outputSchema": {"type": "object"},
            "annotations": {"readOnlyHint": True},
        }
    definition = ToolDefinition("get_status", schema, {"type": "object"}, True)
    op = {
        "name": "get_status",
        "description": "The state of one service.",
        "kind": "status",
        "call": {
            "tool": "get_status",
            "definition_sha256": definition_digest(definition),
            "arguments": {"service": {"$param": "service"}},
        },
        "parameters": {
            "type": "object",
            "properties": {"service": {"type": "string", "maxLength": 64}},
            "required": ["service"],
            "additionalProperties": False,
        },
        "golden": {"service": "api"},
        "columns": [{"name": "state", "path": "$.state"}],
    }
    profile = companion.profile_for(_ORG, [op])
    companion.add_profile(profile)
    companion.default["get_status"] = {"state": "operational"}
    channel = companion.channel()
    reply = await channel.live_op(
        _scope(companion, profile.digest, op), {"service": "remove_all"}, require_current=_always
    )
    assert (reply.status, reply.rows) == ("ok", [["operational"]])
    assert companion.calls == [("get_status", "")]


async def test_a_persons_operation_reads_with_their_own_account(companion: Companion) -> None:
    op = _op(credential_mode="connected")
    profile = companion.profile_for(_ORG, [op])
    companion.add_profile(profile)
    companion.http["/v1/services/api"] = {"state": "operational", "incidents": 0}
    connection, digest = uuid4(), companion.account_profile_digest(_ORG)
    companion.mount.seed(
        f"{companion.worker_id}/{connection}",
        {
            "binding": {
                "worker_id": str(companion.worker_id),
                "org": _ORG,
                "owner": "alice",
                "connection_id": str(connection),
                "generation": 1,
                "profile_digest": digest,
            },
            "state": "active",
            "auth": "bearer",
            "audience": ACCOUNT_AUDIENCE,
            "token": "tok-alice-0b5e",
            "expires_at": int(time.time()) + 600,
        },
    )
    account = WorkerAccountScope(
        worker_id=companion.worker_id,
        org=_ORG,
        namespace="ops",
        requester="alice",
        connection_id=connection,
        connection_generation=1,
        profile_digest=digest,
        approval_generation=1,
    )
    channel = companion.channel()
    reply = await channel.live_op(
        _scope(companion, profile.digest, op, account=account),
        {"id": "api"},
        require_current=_always,
    )
    assert (reply.status, reply.rows) == ("ok", [["operational", 0]])
    assert companion.requests[0].headers["authorization"] == "Bearer tok-alice-0b5e"


class _Worker:
    """A scripted live operation route: it records each request and answers `reply`,
    given the grant's claims."""

    def __init__(self, reply: Callable[[dict[str, Any]], dict[str, Any]] | None = None) -> None:
        self.key = Ed25519PrivateKey.generate()
        self.worker_id = uuid4()
        self.requests: list[httpx.Request] = []
        self.reply = reply or (lambda claims: {"status": "ok", "request_id": claims["request_id"]})

    def claims(self, request: httpx.Request) -> dict[str, Any]:
        return jwt.decode(
            request.headers["authorization"].removeprefix("Bearer "),
            self.key.public_key(),
            algorithms=["EdDSA"],
            audience=f"urn:loom:source-worker:{self.worker_id}",
            issuer="loom",
        )

    def handle(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        body = json.dumps(self.reply(self.claims(request)["grant"])).encode()
        return httpx.Response(
            200, headers={"content-type": "application/json"}, stream=httpx.ByteStream(body)
        )

    def channel(self, grant_seconds: int = 10) -> WorkerReadChannel:
        return WorkerReadChannel(
            worker_id=self.worker_id,
            origin="https://source-worker.example.test",
            issuer="loom",
            signing_key=self.key,
            grant_seconds=grant_seconds,
            max_response_bytes=8_000_000,
            tls=ssl.create_default_context(),
            _transport=httpx.MockTransport(self.handle),
        )

    def scope(self, **fields: Any) -> LiveOpScope:
        values: dict[str, Any] = {
            "worker_id": self.worker_id,
            "org": _ORG,
            "namespace": "ops",
            "registration_id": UUID(int=7),
            "profile_digest": "a" * 64,
            "requester": "alice",
            "op": "service_status",
            "op_sha256": "b" * 64,
            "credential_mode": "service",
        }
        return LiveOpScope(**(values | fields))


async def test_the_grant_signs_the_bodys_digest_the_operation_and_its_mode() -> None:
    worker = _Worker()
    channel = worker.channel(grant_seconds=10)
    try:
        await channel.live_op(
            worker.scope(), {"verbose": False, "id": "Résumé"}, require_current=_always
        )
    finally:
        await channel.close()
    (request,) = worker.requests
    assert (request.method, request.url.path) == ("POST", "/v1/live-op")
    assert request.headers["content-type"] == "application/json"
    assert request.content == '{"params":{"id":"Résumé","verbose":false}}'.encode()
    claims = worker.claims(request)
    assert claims["exp"] - claims["iat"] == 10 - 1 - _CLOCK_SKEW_S
    grant = claims["grant"]
    assert grant == {
        "version": 1,
        "request_id": grant["request_id"],
        "operation": "live_op",
        "binding": {
            "worker_id": str(worker.worker_id),
            "org": _ORG,
            "namespace": "ops",
            "registration_id": str(UUID(int=7)),
            "profile_digest": "a" * 64,
            "requester": "alice",
        },
        "op": "service_status",
        "op_sha256": "b" * 64,
        "credential_mode": "service",
        "account": None,
        "actor": None,
        "body_sha256": hashlib.sha256(request.content).hexdigest(),
    }


async def test_a_cell_of_its_columns_type_or_null_is_kept() -> None:
    kinds = ("string", "integer", "number", "number", "boolean", "datetime", "json")
    cells = ["open", 2, 1.5, 3, False, "2026-03-01T10:00:00Z", '{"a":1}']
    columns = [{"name": f"c{n}", "type": kind} for n, kind in enumerate(kinds)]
    rows = [cells, [None] * len(cells)]
    worker = _Worker(
        lambda claims: {
            "status": "ok",
            "request_id": claims["request_id"],
            "columns": columns,
            "rows": rows,
        }
    )
    channel = worker.channel()
    try:
        reply = await channel.live_op(worker.scope(), {"id": "api"}, require_current=_always)
    finally:
        await channel.close()
    assert reply.rows == rows


@pytest.mark.parametrize(
    "reply",
    [
        {"status": "ok", "request_id": str(uuid4())},
        {"status": "ok", "reason": "bytes"},
        {"status": "refused", "reason": "upstream_error"},
        {"status": "refused"},
        {"status": "unavailable", "reason": "upstream_error", "parameter": "id"},
        {"status": "ok", "retry_after_s": 3},
        {
            "status": "cut_off",
            "reason": "bytes",
            "rows": [["a"]],
            "columns": [{"name": "a", "type": "string"}],
        },
        {"status": "ok", "rows": [["a", "b"]], "columns": [{"name": "a", "type": "string"}]},
        {"status": "ok", "rows": [[{"nested": 1}]], "columns": [{"name": "a", "type": "json"}]},
        *(
            {"status": "ok", "rows": [[cell]], "columns": [{"name": "a", "type": kind}]}
            for kind, cell in (
                ("integer", "x"),
                ("integer", True),
                ("integer", 1.5),
                ("number", False),
                ("number", "1"),
                ("boolean", 1),
                ("string", 3),
                ("datetime", 1767225600),
                ("json", [1]),
                ("json", 1),
            )
        ),
        {"status": "ok", "rate": {"retry-after": "x" * 65}},
        {"status": "ok", "document": None},
    ],
)
async def test_a_reply_that_does_not_hold_together_is_denied(reply: dict[str, Any]) -> None:
    worker = _Worker(lambda claims: {"request_id": claims["request_id"]} | reply)
    channel = worker.channel()
    try:
        with pytest.raises(WorkerReadRefused, match="denied"):
            await channel.live_op(worker.scope(), {"id": "api"}, require_current=_always)
    finally:
        await channel.close()


async def test_parameters_past_the_workers_bound_are_never_sent() -> None:
    worker = _Worker()
    channel = worker.channel()
    try:
        for params in ({"id": "x" * 524_288}, {"id": float("nan")}, {"id": object()}):
            with pytest.raises(WorkerReadRefused, match="unsupported"):
                await channel.live_op(worker.scope(), params, require_current=_always)
        assert worker.requests == []
        fits = {"id": "x" * (524_288 - len('{"params":{"id":""}}'))}
        await channel.live_op(worker.scope(), fits, require_current=_always)
        assert len(worker.requests[0].content) == 524_288
    finally:
        await channel.close()


async def test_an_authority_lost_during_the_call_is_denied() -> None:
    worker = _Worker()
    channel = worker.channel()
    try:
        with pytest.raises(WorkerReadRefused, match="denied"):
            await channel.live_op(worker.scope(), {"id": "api"}, require_current=_never)
        with pytest.raises(WorkerReadRefused, match="denied"):
            await channel.live_op(
                worker.scope(worker_id=uuid4()), {"id": "api"}, require_current=_always
            )
    finally:
        await channel.close()
    assert len(worker.requests) == 1


def test_the_digest_loom_approves_an_operation_by_is_the_workers() -> None:
    """Fails when Loom and the source worker would hash one operation apart, so every
    run of it would be refused as changed."""
    vector = json.loads(_VECTOR.read_text())
    assert op_sha256(vector["op"]) == vector["sha256"]

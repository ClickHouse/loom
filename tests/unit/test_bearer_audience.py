"""An audience-bound token (`aud_principal`) outside the op endpoint: a route that cannot
keep its answer to the audience refuses it 403 `audience_unsupported`, counted once, and
so do MCP's prompts and resources, before anything is rendered."""

from __future__ import annotations

from typing import Any

import pytest
from fastapi import HTTPException

from server.auth import bearer
from server.auth.jwt import AuthInfo
from server.transport import mcp
from tests.unit.principals import principal


@pytest.fixture
def refusals(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    from server.observability.metrics import auth_refusal_reason

    counted: list[str] = []

    def record(error: Any, *, transport: str, surface: str = "other", n: int = 1) -> None:
        counted.append(auth_refusal_reason(error))

    monkeypatch.setattr(bearer, "record_auth_refusal", record)
    monkeypatch.setattr("server.observability.metrics.record_auth_refusal", record)
    return counted


def _serving(monkeypatch: pytest.MonkeyPatch, auth: AuthInfo) -> None:
    async def verify(token: str, **_: Any) -> AuthInfo:
        return auth

    monkeypatch.setattr(bearer, "verify_bearer", verify)


async def test_a_route_that_cannot_keep_to_the_audience_refuses_the_token(
    monkeypatch: pytest.MonkeyPatch, refusals: list[str]
) -> None:
    _serving(monkeypatch, principal("viewer", aud_principal="group:g"))
    with pytest.raises(HTTPException) as refused:
        await bearer.verify_bearer_header("Bearer t")
    assert refused.value.status_code == 403
    assert refused.value.detail["reason"] == "audience_unsupported"
    assert refusals == ["audience_unsupported"]


async def test_a_route_that_keeps_to_it_and_a_plain_token_pass(
    monkeypatch: pytest.MonkeyPatch, refusals: list[str]
) -> None:
    bound = principal("viewer", aud_principal="group:g")
    _serving(monkeypatch, bound)
    assert await bearer.verify_bearer_header("Bearer t", audience="route") is bound
    plain = principal("viewer")
    _serving(monkeypatch, plain)
    assert await bearer.verify_bearer_header("Bearer t") is plain
    assert refusals == []


@pytest.mark.parametrize("method", ["prompts/get", "resources/read"])
async def test_mcp_prompts_and_resources_refuse_the_token_before_rendering(
    monkeypatch: pytest.MonkeyPatch, refusals: list[str], method: str
) -> None:
    async def rendered(*_: Any, **__: Any) -> dict[str, Any]:
        raise AssertionError("nothing is rendered for an audience-bound token")

    monkeypatch.setattr(mcp, "_get_prompt", rendered)
    monkeypatch.setattr(mcp, "_read_resource", rendered)
    monkeypatch.setattr(mcp.mcp_skills, "answer", lambda *_: None)
    request = {"jsonrpc": "2.0", "id": 1, "method": method, "params": {"name": "x", "uri": "x"}}
    answer = await mcp._dispatch_request(request, principal("viewer", aud_principal="group:g"))
    assert answer is not None and answer["error"]["data"]["reason"] == "audience_unsupported"
    assert refusals == ["audience_unsupported"]

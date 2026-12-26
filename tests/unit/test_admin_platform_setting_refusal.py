"""The refusal of a settings change by a caller who is not a platform admin
(`server/insights/app/admin_routes.py`): it names the setting asked for, so an org admin
who meets one in a status or a dry run learns who can change it. An unknown name keeps
the generic refusal, and a caller with no verified token learns nothing of the name.
"""

from __future__ import annotations

from typing import Any
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi import FastAPI

from server.auth import bearer
from server.auth.jwt import AuthInfo
from server.insights.app import admin_routes, settings_changes
from server.settings import settings
from tests.unit.principals import principal

PATH = "/v1/admin/settings.set"
GENERIC = "this admin endpoint requires the PLATFORM_ADMIN role"


def _app() -> FastAPI:
    app = FastAPI()
    app.include_router(admin_routes.admin_router)
    return app


def _as(monkeypatch: pytest.MonkeyPatch, auth: AuthInfo | None) -> AsyncMock:
    """Every request carries `auth`'s verified token (None: no token); the change
    itself is recorded, never applied."""

    async def verify(header: str | None) -> AuthInfo | None:
        return auth

    monkeypatch.setattr(type(settings), "auth_actually_required", lambda self: True)
    monkeypatch.setattr(bearer, "verify_bearer_header", verify)
    change = AsyncMock(return_value=(None, []))
    monkeypatch.setattr(settings_changes, "change", change)
    return change


async def _post(body: dict[str, Any] | str) -> httpx.Response:
    transport = httpx.ASGITransport(app=_app(), raise_app_exceptions=False)
    headers = {"authorization": "Bearer token"}
    async with httpx.AsyncClient(transport=transport, base_url="https://loom.example") as client:
        if isinstance(body, str):
            headers["content-type"] = "application/json"
            return await client.post(PATH, content=body, headers=headers)
        return await client.post(PATH, json=body, headers=headers)


@pytest.mark.parametrize(
    "body",
    [
        {"name": "vector_method_default_memory", "value": "codes_first"},
        {"name": "vector_index_memory_budget_bytes", "value": 0},
        {"name": "vector_index_memory_org_share_max", "value": 0.5},
    ],
)
async def test_an_org_admin_is_told_the_setting_is_a_platform_setting(
    monkeypatch: pytest.MonkeyPatch, body: dict[str, Any]
) -> None:
    change = _as(monkeypatch, principal("org_admin", namespaces=()))
    answer = await _post(body)

    assert answer.status_code == 403
    detail = answer.json()["detail"]
    assert detail["code"] == "AUTH_INSUFFICIENT"
    assert detail["message"].startswith(f"{body['name']} is a platform setting")
    assert "PLATFORM_ADMIN" in detail["message"]
    change.assert_not_awaited()


async def test_a_platform_admin_is_accepted(monkeypatch: pytest.MonkeyPatch) -> None:
    change = _as(monkeypatch, principal("platform_admin", namespaces=()))
    answer = await _post({"name": "vector_index_memory_budget_bytes", "value": 0})

    assert answer.status_code == 200, answer.text
    assert change.await_args is not None
    assert change.await_args.args == ("vector_index_memory_budget_bytes", 0)


@pytest.mark.parametrize(
    "body",
    [
        {"name": "no_such_setting", "value": 1},
        {"value": 1},
        {"name": ["vector_method_default_memory"], "value": 1},
        '"vector_index_memory_budget_bytes"',
        "[1, 2]",
    ],
)
async def test_a_body_that_names_no_setting_keeps_the_generic_refusal(
    monkeypatch: pytest.MonkeyPatch, body: dict[str, Any] | str
) -> None:
    _as(monkeypatch, principal("org_admin", namespaces=()))
    answer = await _post(body)

    assert answer.status_code == 403
    assert answer.json()["detail"]["message"].startswith(GENERIC)


async def test_a_body_nested_past_the_parsers_depth_keeps_the_generic_refusal(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the refusal's read of a body raises `RecursionError` out of the gate,
    which answered 500. The body is sent as text: the route parses a JSON body itself,
    before the gate, and refuses one it cannot read."""
    _as(monkeypatch, principal("org_admin", namespaces=()))
    transport = httpx.ASGITransport(app=_app(), raise_app_exceptions=False)
    headers = {"authorization": "Bearer token", "content-type": "text/plain"}
    async with httpx.AsyncClient(transport=transport, base_url="https://loom.example") as client:
        answer = await client.post(PATH, content="[" * 100_000 + "]" * 100_000, headers=headers)

    assert answer.status_code == 403
    assert answer.json()["detail"]["message"].startswith(GENERIC)


async def test_a_caller_without_a_token_is_told_nothing_of_the_name(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _as(monkeypatch, None)
    answer = await _post({"name": "vector_index_memory_budget_bytes", "value": 0})

    assert answer.status_code == 401
    assert "vector_index_memory_budget_bytes" not in answer.text


async def test_another_admin_route_keeps_the_generic_refusal(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _as(monkeypatch, principal("org_admin", namespaces=()))
    transport = httpx.ASGITransport(app=_app(), raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url="https://loom.example") as client:
        answer = await client.post(
            "/v1/admin/settings.history",
            json={"name": "vector_index_memory_budget_bytes"},
            headers={"authorization": "Bearer token"},
        )
    assert answer.status_code == 403
    assert answer.json()["detail"]["message"].startswith(GENERIC)

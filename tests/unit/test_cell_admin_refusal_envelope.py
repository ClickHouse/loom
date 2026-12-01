"""What a cell action answers decides what the coordinator records: a refusal before
the endpoint runs carries the before-business envelope (known no action), and a
failure after the business started never does (unsettled)."""

from __future__ import annotations

import asyncio
from typing import Any
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi import FastAPI

from server.cli import cell_each_http
from server.core.hashing import sha256_value
from server.insights.app import cell_admin_auth
from server.insights.app import cell_admin_routes as routes
from server.insights.app.cell_admin_auth import AutomationBinding, VerifiedCellAdmin
from server.settings import settings
from tests.unit.principals import principal

_RUN_ID = "a046002d-c888-4b54-852b-167f1cb8a443"
_TARGET = {
    "cell": "alpha",
    "deployment_id": "deploy-alpha",
    "automation": {"name": "automation-alpha"},
}


def _sent(action: str, arguments: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any]]:
    """The body the coordinator sends and the state it judges the answer against."""
    digest = sha256_value({"action": action, "arguments": arguments})
    state = {
        "run_id": _RUN_ID,
        "outcomes": {"alpha": {"attempt": 1}},
        "command": {"action": action, "digest": digest},
    }
    return {"context": cell_each_http._context(_TARGET, state), **arguments}, state


async def _post(app: FastAPI, action: str, body: dict[str, Any]) -> httpx.Response:
    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url="https://cell.example") as client:
        return await client.post("/v1/admin/cell." + action, json=body)


def _app() -> FastAPI:
    app = FastAPI()
    app.include_router(routes.cell_admin_router)
    return app


def _authenticated(monkeypatch: pytest.MonkeyPatch) -> None:
    auth = principal(
        "platform_admin", namespaces=(), subject="sa:automation-alpha", token_id="token"
    )

    async def admitted(request: Any) -> Any:
        return auth

    monkeypatch.setattr(type(settings), "auth_actually_required", lambda self: True)
    monkeypatch.setattr(cell_admin_auth, "require_admin", admitted)


async def test_a_missing_bearer_is_a_known_no_action(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(type(settings), "auth_actually_required", lambda self: True)
    business = AsyncMock(side_effect=AssertionError("business reached"))
    monkeypatch.setattr(routes.actions, "settings_list", business)
    body, state = _sent("settings_list", {})
    response = await _post(_app(), "settings_list", body)
    assert response.status_code == 401
    answer = response.json()
    assert answer["phase"] == "before_business"
    assert cell_each_http._no_action(answer, _TARGET, state) == "AUTOMATION_REQUIRED"
    business.assert_not_awaited()


async def test_a_request_model_refusal_is_a_known_no_action(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _authenticated(monkeypatch)
    verify = AsyncMock(side_effect=AssertionError("verification reached"))
    monkeypatch.setattr(routes, "verify_automation", verify)
    arguments = {"subject": "acme/user:alice", "reason": "retire"}
    body, state = _sent("subject_revoke", arguments)
    response = await _post(_app(), "subject_revoke", body)
    assert response.status_code == 422
    answer = response.json()
    assert cell_each_http._no_action(answer, _TARGET, state) == "INVALID_ARGUMENTS"
    verify.assert_not_awaited()


async def test_a_deadline_inside_finish_after_record_is_not_a_refusal(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.auth import subject_revocation

    _authenticated(monkeypatch)
    auth = principal(
        "platform_admin", namespaces=(), subject="sa:automation-alpha", token_id="token"
    )
    verified = VerifiedCellAdmin(
        auth, AutomationBinding("alpha", "deploy-alpha", "automation-alpha", "A" * 43)
    )
    monkeypatch.setattr(routes, "verify_automation", AsyncMock(return_value=verified))
    monkeypatch.setattr(routes.audit, "emit_strict", AsyncMock(return_value="f" * 64))
    monkeypatch.setattr(routes, "ACTION_TIMEOUT_S", 0.2)
    monkeypatch.setattr(subject_revocation, "refusal", lambda subject: "")
    record = AsyncMock(return_value=({"jti": "sa:retired"}, False))

    async def finish(*args: Any, **kwargs: Any) -> Any:
        await asyncio.sleep(10)

    monkeypatch.setattr(subject_revocation, "record", record)
    monkeypatch.setattr(subject_revocation, "finish", finish)
    body, state = _sent("subject_revoke", {"subject": "sa:retired", "reason": "retire"})
    response = await _post(_app(), "subject_revoke", body)
    record.assert_awaited_once()
    assert response.status_code == 500
    answer = response.json() if "json" in response.headers.get("content-type", "") else {}
    assert cell_each_http._no_action(answer, _TARGET, state) is None

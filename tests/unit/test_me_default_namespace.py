"""`GET /v1/me/default-namespace`: where a call from the bearer's token that names no
namespace lands, as MCP and the token mint resolve it (`caller_home`)."""

from __future__ import annotations

from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from server.auth.jwt import AuthInfo
from server.identity.app import caller_home, me_routes
from server.operations.base import Role

PATH = "/v1/me/default-namespace"


def _token(**over: Any) -> AuthInfo:
    fields: dict[str, Any] = {
        "subject": "fred@example.test",
        "org": "agt",
        "namespaces": ("agt-team", "personal-fred"),
        "roles": (Role.WRITER,),
        "is_service_account": False,
        **over,
    }
    return AuthInfo(**fields)


@pytest.fixture
def asked(monkeypatch: pytest.MonkeyPatch) -> list[tuple[AuthInfo, str]]:
    """Each (token, org) the route asks the resolver about; it answers by the token."""
    calls: list[tuple[AuthInfo, str]] = []

    async def resolver(auth: AuthInfo, org: str, *, assistant: bool = False) -> Any:
        calls.append((auth, org))
        if auth.saves_to:
            return auth.saves_to, []
        return "", ["agt-team"]

    monkeypatch.setattr(caller_home, "default_and_readable", resolver)
    return calls


def _client(monkeypatch: pytest.MonkeyPatch, token: AuthInfo | None) -> TestClient:
    async def verified(header: str | None, **_: Any) -> AuthInfo | None:
        return token

    monkeypatch.setattr("server.auth.bearer.verify_bearer_header", verified)
    app = FastAPI()
    me_routes.attach(app)
    return TestClient(app)


def test_it_answers_the_namespace_mcp_fills_in(monkeypatch, asked) -> None:
    token = _token(saves_to="personal-fred")
    r = _client(monkeypatch, token).get(PATH, headers={"Authorization": "Bearer t"})
    assert r.status_code == 200, r.text
    assert r.json() == {"org": "agt", "namespace": "personal-fred", "readable": []}
    assert asked == [(token, "agt")]


def test_a_token_with_no_default_is_told_what_it_may_name(monkeypatch, asked) -> None:
    r = _client(monkeypatch, _token()).get(PATH, headers={"Authorization": "Bearer t"})
    assert r.json() == {"org": "agt", "namespace": "", "readable": ["agt-team"]}


def test_no_bearer_is_refused(monkeypatch, asked) -> None:
    assert _client(monkeypatch, None).get(PATH).status_code == 401
    assert asked == []

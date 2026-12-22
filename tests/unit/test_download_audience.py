"""`GET /v1/knowledge.download` under an audience (`X-Loom-Audience`): a document of a
namespace the audience reads is served as `knowledge.get` reads it, whoever wrote it, and
the download echoes the audience; a namespace the audience does not read is refused. A
document's end user records who wrote it and scopes no read, on either path.

The route runs on the real app with the store faked, as in
test_knowledge_download_text.py.
"""

from __future__ import annotations

import asyncio
from typing import Any

import pytest
from fastapi.testclient import TestClient

from server.auth import reach, sharing
from server.knowledge.api.models_knowledge import KnowledgeGetInput
from server.knowledge.app import document_reads
from tests.unit.test_knowledge_download_text import TEXT, URL, _row, _serve


@pytest.fixture
def read_by_audience() -> set[str]:
    """The namespaces the audience `group:g` reads."""
    return {"team-alerts"}


@pytest.fixture
def client(monkeypatch: pytest.MonkeyPatch, read_by_audience: set[str]) -> TestClient:
    from server import settings as settings_mod
    from server.main import app

    monkeypatch.setattr(settings_mod.settings, "auth_required", False)

    async def _groups(org: str) -> set[str]:
        return {"group:g"}

    async def _namespaces(org: str, audience: reach.Audience) -> frozenset[str]:
        return frozenset(read_by_audience)

    monkeypatch.setattr(sharing, "groups_with_members", _groups)
    monkeypatch.setattr(reach, "_namespaces", _namespaces)
    return TestClient(app, base_url="http://localhost")


def test_a_document_a_user_wrote_is_served_to_an_audience_as_knowledge_get_reads_it(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    row = _row(user_id="u-17")
    _serve(monkeypatch, row)

    r = client.get(URL, headers={reach.AUDIENCE_HEADER: "Group:G"})

    assert r.status_code == 200, r.text
    assert r.text == TEXT
    assert r.headers[reach.AUDIENCE_HEADER] == "group:g"

    async def _get() -> Any:
        group = reach.Audience("group", name="g", sent="group:g")
        with reach.bound(reach.Reach(org="acme", audience=group)):
            inp = KnowledgeGetInput(org="acme", namespace=row.namespace, source_uri=row.source_uri)
            return await document_reads._ordinary_get_row(inp)

    assert asyncio.run(_get()) == row


def test_with_no_audience_the_download_carries_no_echo(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    _serve(monkeypatch, _row(user_id="u-17"))

    r = client.get(URL)

    assert r.status_code == 200, r.text
    assert reach.AUDIENCE_HEADER not in r.headers


def test_a_namespace_the_audience_does_not_read_is_refused(
    client: TestClient, monkeypatch: pytest.MonkeyPatch, read_by_audience: set[str]
) -> None:
    read_by_audience.clear()
    _serve(monkeypatch, _row())

    r = client.get(URL, headers={reach.AUDIENCE_HEADER: "group:g"})

    assert r.status_code == 403, r.text
    assert r.json()["detail"]["code"] == "AUTH_INSUFFICIENT"
    assert reach.AUDIENCE_HEADER not in r.headers


def test_a_bound_token_sent_for_another_audience_is_refused_and_counted(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """403 `audience_bound` before any read, counted in `loom.auth.refusals` as the op
    endpoint counts it."""
    from server.knowledge.app import download_routes
    from server.observability.metrics import auth_refusal_reason
    from tests.unit.principals import principal

    bound = principal("viewer", org="acme", namespaces=("team-alerts",), aud_principal="group:g")

    async def verify(*_: Any, **__: Any) -> Any:
        return bound

    counted: list[str] = []
    monkeypatch.setattr(download_routes, "verify_bearer_header", verify)
    monkeypatch.setattr(
        download_routes,
        "record_auth_refusal",
        lambda error, **_: counted.append(auth_refusal_reason(error)),
    )
    _serve(monkeypatch, None)

    r = client.get(URL, headers={reach.AUDIENCE_HEADER: "everyone"})

    assert r.status_code == 403, r.text
    assert r.json()["detail"]["reason"] == "audience_bound"
    assert counted == ["audience_bound"]


def test_the_gate_s_own_refusal_answers_as_the_route_always_did(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Only the audience's refusals keep their reason: a typed refusal of the gate itself
    is the route's plain 403, its message alone."""
    from server.core.errors import AuthInsufficientError
    from server.knowledge.app import download_routes

    async def refuse(*_: Any, **__: Any) -> None:
        raise AuthInsufficientError("no viewer on team-alerts", reason="namespace_role")

    monkeypatch.setattr(download_routes, "check_authorized", refuse)
    _serve(monkeypatch, _row())

    r = client.get(URL, headers={reach.AUDIENCE_HEADER: "group:g"})

    assert r.status_code == 403, r.text
    detail = r.json()["detail"]
    assert (detail["code"], detail["message"]) == ("AUTH_INSUFFICIENT", "no viewer on team-alerts")
    assert "reason" not in detail


@pytest.mark.parametrize("header", [None, "group:g"])
def test_a_bot_that_must_name_an_audience_downloads_only_under_one(
    client: TestClient, monkeypatch: pytest.MonkeyPatch, header: str | None
) -> None:
    """Fails when a bot registered to require an audience downloads a document kept to no
    one, or is refused one it names an audience for. The refusal is 400 `audience_required`
    before any read, counted as the op endpoint counts it."""
    from server.auth.bot_flags import BotFlags
    from server.knowledge.app import download_routes
    from server.observability.metrics import auth_refusal_reason
    from tests.unit.principals import principal

    flagged = principal(
        "viewer",
        org="acme",
        namespaces=("team-alerts",),
        bot_flags=BotFlags(require_audience=True),
    )

    async def verify(*_: Any, **__: Any) -> Any:
        return flagged

    counted: list[str] = []
    monkeypatch.setattr(download_routes, "verify_bearer_header", verify)
    monkeypatch.setattr(
        download_routes,
        "record_auth_refusal",
        lambda error, **_: counted.append(auth_refusal_reason(error)),
    )
    _serve(monkeypatch, _row() if header else None)

    r = client.get(URL, headers={reach.AUDIENCE_HEADER: header} if header else {})

    if header is None:
        assert r.status_code == 400, r.text
        detail = r.json()["detail"]
        assert (detail["code"], detail["reason"]) == ("VALIDATION_FAILED", "audience_required")
        assert detail["message"].startswith("this bot must name an audience")
        assert "audience argument" in detail["message"]
        assert counted == ["audience_required"]
    else:
        assert r.status_code == 200, r.text
        assert r.headers[reach.AUDIENCE_HEADER] == "group:g"
        assert counted == []

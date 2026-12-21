"""A delegation token's checks on every request fail closed (`consent.verify`): a read
that decides whether the bot, the person or the token still holds and cannot be made
answers 503 `AUTH_UNAVAILABLE` before the op's handler runs, and is counted as
`loom.auth.delegation{outcome="unavailable"}`; a bot or person that ended answers 401
`delegation_inactive`."""

from __future__ import annotations

import time
from typing import Any

import pytest
from fastapi import FastAPI
from starlette.testclient import TestClient

from server.auth import authz, consent, fail_closed, revocation
from server.auth.jwt import TokenError, authenticate_token, mint_token
from server.core.errors import BackendUnavailableError
from server.observability import metrics
from server.settings import settings
from server.transport import http as http_mod

CID = "d" * 32


def _token() -> str:
    """A delegation token as the exchange mints it: Ada, read by the help desk bot."""
    now = int(time.time())
    return mint_token(
        "ada",
        "acme",
        ["support"],
        [],
        ns_roles={"support": "viewer"},
        ttl_seconds=300,
        is_service_account=False,
        issued_at=now,
        parents=[CID],
        parent_subjects=["sa:helpdesk"],
        parent_iats=[now],
        creator="ada",
        reads_as_creator=True,
        ceiling_bound=True,
        act="sa:helpdesk",
        delegation_id=CID,
    )


class Checks:
    """The reads `consent.verify` makes, each failing or ending on request, and what the
    request counted and ran."""

    def __init__(self) -> None:
        self.bot = "active"  # active | ended | unreadable
        self.account = "active"  # active | inactive | unreadable
        self.outcomes: list[str] = []
        self.handled: list[str] = []


@pytest.fixture
def checks(monkeypatch: pytest.MonkeyPatch) -> Checks:
    c = Checks()

    async def bot_ended(name: str) -> bool:
        assert name == "helpdesk"
        if c.bot == "unreadable":
            raise BackendUnavailableError("cannot read the bot's row")
        return c.bot == "ended"

    async def account_active(org: str, person: str) -> bool:
        assert (org, person) == ("acme", "ada")
        if c.account == "unreadable":
            fail_closed.note_unreadable()
        return c.account == "active"

    async def run_handler(op: Any, payload: Any, call: Any) -> Any:
        c.handled.append(op.name)
        raise AssertionError("the handler ran for a refused token")

    monkeypatch.setattr(settings, "auth_delegation_enabled", True)
    monkeypatch.setattr(settings, "auth_required", True)
    monkeypatch.setattr(type(settings), "auth_actually_required", lambda self: True)
    monkeypatch.setattr(authz, "bot_ended", bot_ended)
    monkeypatch.setattr(consent, "creator_account_active", account_active)
    monkeypatch.setattr(metrics, "record_delegation", lambda *, outcome: c.outcomes.append(outcome))
    monkeypatch.setattr(http_mod, "_emit_event", lambda *a, **k: None)
    monkeypatch.setattr(http_mod, "_run_handler", run_handler)
    return c


def _search(token: str) -> Any:
    app = FastAPI()
    app.include_router(http_mod.build_router())
    return TestClient(app).post(
        "/v1/memory.search",
        json={"query": "refund policy", "namespace": "support"},
        headers={"Authorization": f"Bearer {token}"},
    )


@pytest.mark.parametrize("unreadable", ["bot", "account"])
def test_a_read_that_cannot_be_made_answers_503_before_the_handler(
    checks: Checks, unreadable: str
) -> None:
    setattr(checks, unreadable, "unreadable")
    r = _search(_token())
    assert r.status_code == 503, r.text
    assert r.json()["detail"]["code"] == "AUTH_UNAVAILABLE"
    assert checks.handled == [] and checks.outcomes == ["unavailable"]


def test_a_stale_revocation_list_answers_503_before_the_handler(
    checks: Checks, monkeypatch: pytest.MonkeyPatch
) -> None:
    stale = settings.jwt_revocation_max_stale_seconds + 60
    monkeypatch.setattr(revocation, "_loaded", True)
    monkeypatch.setattr(revocation, "_loaded_at", time.monotonic() - stale)
    r = _search(_token())
    assert (r.status_code, r.json()["detail"]["code"]) == (503, "AUTH_UNAVAILABLE")
    assert checks.handled == [] and checks.outcomes == ["unavailable"]


@pytest.mark.parametrize("ended", ["bot", "account", "setting"])
def test_a_bot_person_or_setting_that_ended_answers_401_delegation_inactive(
    checks: Checks, monkeypatch: pytest.MonkeyPatch, ended: str
) -> None:
    if ended == "bot":
        checks.bot = "ended"
    elif ended == "account":
        checks.account = "inactive"
    else:
        monkeypatch.setattr(settings, "auth_delegation_enabled", False)
    r = _search(_token())
    assert r.status_code == 401, r.text
    assert r.json()["detail"]["reason"] == "delegation_inactive"
    assert checks.handled == [] and checks.outcomes == ["inactive"]


async def test_a_token_whose_bot_and_person_hold_is_admitted(checks: Checks) -> None:
    auth = await authenticate_token(_token())
    assert (auth.subject, auth.act, auth.delegation_id) == ("ada", "sa:helpdesk", CID)
    assert checks.outcomes == []


async def test_a_token_without_a_delegation_reads_nothing_of_it(checks: Checks) -> None:
    checks.bot = checks.account = "unreadable"
    auth = await authenticate_token(mint_token("ada", "acme", ["support"], ["viewer"]))
    assert auth.act == "" and checks.outcomes == []


async def test_the_consent_row_is_never_read_per_request(
    checks: Checks, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def by_id(*_a: Any) -> None:
        raise AssertionError("a request read the consent row")

    monkeypatch.setattr(consent, "by_id", by_id)
    assert (await authenticate_token(_token())).delegation_id == CID
    # A revoked consent ends the token through the revocation list, by its parent; so
    # does the bot's revocation, by its parent subject.
    for revoked in (CID, "sa:helpdesk"):
        monkeypatch.setattr(revocation, "_revoked_jtis", frozenset({revoked}))
        with pytest.raises(TokenError) as e:
            await authenticate_token(_token())
        assert e.value.reason == "revoked"

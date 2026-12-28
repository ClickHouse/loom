"""A delegation token's checks on every request fail closed (`consent.verify`): a read
that decides whether the bot, the person or the token still holds and cannot be made
answers 503 `AUTH_UNAVAILABLE` before the op's handler runs, and is counted as
`loom.auth.delegation{outcome="unavailable"}` where the 503 is answered; a bot or person
that ended answers 401 `delegation_inactive`."""

from __future__ import annotations

import time
from typing import Any

import pytest
from fastapi import FastAPI
from starlette.testclient import TestClient

from server.auth import authz, consent, fail_closed, revocation, sharing
from server.auth.jwt import (
    AuthUnavailable,
    TokenError,
    authenticate_token,
    mint_token,
    verify_token,
)
from server.core.errors import BackendUnavailableError
from server.observability import metrics
from server.settings import settings
from server.transport import http as http_mod
from tests.unit.delegation_tokens import CONSENT, delegation_token


class Checks:
    """The reads `consent.verify` makes, each failing or ending on request, and what the
    request counted and ran."""

    def __init__(self) -> None:
        self.bot = "active"  # active | ended | unreadable
        self.account = "active"  # active | inactive | unreadable
        self.outcomes: list[str] = []
        self.handled: list[str] = []
        self.groups: list[str] | None = ["group:support-team"]  # None: unreadable
        self.groups_read = 0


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

    async def groups_of(org: str, principal: str) -> list[str]:
        assert (org, principal) == ("acme", "ada")
        c.groups_read += 1
        if c.groups is None:
            raise RuntimeError("the grant store is away")
        return c.groups

    async def run_handler(op: Any, payload: Any, call: Any) -> Any:
        c.handled.append(op.name)
        raise AssertionError("the handler ran for a refused token")

    monkeypatch.setattr(settings, "auth_delegation_enabled", True)
    monkeypatch.setattr(settings, "auth_required", True)
    monkeypatch.setattr(type(settings), "auth_actually_required", lambda self: True)
    monkeypatch.setattr(authz, "bot_ended", bot_ended)
    monkeypatch.setattr(consent, "creator_account_active", account_active)
    monkeypatch.setattr(sharing, "groups_of", groups_of)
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
    r = _search(delegation_token())
    assert r.status_code == 503, r.text
    assert r.json()["detail"]["code"] == "AUTH_UNAVAILABLE"
    assert checks.handled == [] and checks.outcomes == ["unavailable"]


def _stale_revocation_list(monkeypatch: pytest.MonkeyPatch) -> None:
    stale = settings.jwt_revocation_max_stale_seconds + 60
    monkeypatch.setattr(revocation, "_loaded", True)
    monkeypatch.setattr(revocation, "_loaded_at", time.monotonic() - stale)


def test_a_stale_revocation_list_answers_503_before_the_handler(
    checks: Checks, monkeypatch: pytest.MonkeyPatch
) -> None:
    _stale_revocation_list(monkeypatch)
    r = _search(delegation_token())
    assert (r.status_code, r.json()["detail"]["code"]) == (503, "AUTH_UNAVAILABLE")
    assert checks.handled == [] and checks.outcomes == ["unavailable"]


@pytest.mark.parametrize("unreadable", ["bot", "account", "revocation list"])
async def test_a_503_no_client_is_answered_is_not_counted(
    checks: Checks, monkeypatch: pytest.MonkeyPatch, unreadable: str
) -> None:
    """`/v1/health` serves a token it cannot judge as an anonymous caller: the check
    still fails closed, but no client was answered a 503, so nothing is counted."""
    from starlette.requests import Request

    from server import health

    if unreadable == "revocation list":
        _stale_revocation_list(monkeypatch)
    else:
        setattr(checks, unreadable, "unreadable")
    with pytest.raises(AuthUnavailable) as raised:
        await authenticate_token(delegation_token())
    assert raised.value.delegation
    headers = [(b"authorization", f"Bearer {delegation_token()}".encode())]
    assert await health._platform_admin(Request({"type": "http", "headers": headers})) is None
    assert checks.outcomes == []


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
    r = _search(delegation_token())
    assert r.status_code == 401, r.text
    assert r.json()["detail"]["reason"] == "delegation_inactive"
    assert checks.handled == [] and checks.outcomes == ["inactive"]


@pytest.mark.parametrize(
    ("bot", "answer", "outcome"),
    [("ended", (401, "delegation_inactive"), "inactive"), ("unreadable", (503, ""), "unavailable")],
)
def test_a_refusal_in_a_cell_is_counted_once(
    checks: Checks, monkeypatch: pytest.MonkeyPatch, bot: str, answer: Any, outcome: str
) -> None:
    """In a cell the tenancy middleware authenticates a `/v1/me/*` call before its route:
    it answers a 503 itself, and passes a refused token on to the route, which refuses it
    again. Either way the answer counts once."""
    from fastapi import Header

    from server.auth.bearer import verify_bearer_header
    from server.core import cell
    from server.transport.tenancy_gate import TenancyMiddleware

    checks.bot = bot
    monkeypatch.setattr(settings, "cell", "c1")
    monkeypatch.setattr(cell, "gate_reason", lambda: "")
    app = FastAPI()

    @app.get("/v1/me/probe")
    async def probe(authorization: str = Header()) -> None:
        await verify_bearer_header(authorization)
        checks.handled.append("probe")

    app.add_middleware(TenancyMiddleware)
    r = TestClient(app).get(
        "/v1/me/probe", headers={"Authorization": f"Bearer {delegation_token()}"}
    )
    assert (r.status_code, r.json()["detail"].get("reason", "")) == answer
    assert checks.handled == [] and checks.outcomes == [outcome]


async def test_a_token_whose_bot_and_person_hold_is_admitted(checks: Checks) -> None:
    auth = await authenticate_token(delegation_token())
    assert (auth.subject, auth.act, auth.delegation_id) == ("ada", "sa:helpdesk", CONSENT)
    assert checks.outcomes == []


async def test_a_token_without_a_delegation_reads_nothing_of_it(checks: Checks) -> None:
    checks.bot = checks.account = "unreadable"
    auth = await authenticate_token(mint_token("ada", "acme", ["support"], ["viewer"]))
    assert auth.act == "" and checks.outcomes == []


async def test_the_consent_row_is_never_read_per_request(
    checks: Checks, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def read(*_a: Any) -> None:
        raise AssertionError("a request read the consent row")

    monkeypatch.setattr(consent, "_one", read)
    assert (await authenticate_token(delegation_token())).delegation_id == CONSENT
    # A revoked consent ends the token through the revocation list, the person to approve
    # again; the bot's revocation ends it by its parent subject. A disable cuts the bot off
    # and revokes its consents, and its tokens stay `revoked`.
    later = int(time.time()) + 60
    for revoked, cut_off, reason in (
        ({CONSENT}, {}, "delegation_required"),
        ({"sa:helpdesk"}, {}, "revoked"),
        ({CONSENT}, {"sa:helpdesk": later}, "revoked"),
    ):
        monkeypatch.setattr(revocation, "_revoked_jtis", frozenset(revoked))
        monkeypatch.setattr(revocation, "_cut_off", cut_off)
        with pytest.raises(TokenError) as e:
            await authenticate_token(delegation_token())
        assert e.value.reason == reason


async def test_a_group_consent_token_holds_while_the_person_is_in_its_group(
    checks: Checks,
) -> None:
    auth = await authenticate_token(delegation_token(delegation_group="support-team"))
    assert (auth.subject, auth.delegation_group) == ("ada", "support-team")
    assert checks.groups_read == 1 and checks.outcomes == []
    # A token under the person's own consent reads no group.
    await authenticate_token(delegation_token())
    assert checks.groups_read == 1


def test_a_person_who_left_the_group_answers_401_delegation_inactive(checks: Checks) -> None:
    checks.groups = ["group:sales"]
    r = _search(delegation_token(delegation_group="support-team"))
    assert r.status_code == 401, r.text
    assert r.json()["detail"]["reason"] == "delegation_inactive"
    assert checks.handled == []


def test_groups_that_cannot_be_read_answer_503_before_the_handler(checks: Checks) -> None:
    checks.groups = None
    r = _search(delegation_token(delegation_group="support-team"))
    assert (r.status_code, r.json()["detail"]["code"]) == (503, "AUTH_UNAVAILABLE")
    assert checks.handled == [] and checks.outcomes == ["unavailable"]


def test_a_group_without_a_bot_reading_is_a_malformed_token() -> None:
    now = int(time.time())
    token = mint_token(
        "ada",
        "acme",
        ["support"],
        [],
        ttl_seconds=300,
        is_service_account=False,
        issued_at=now,
        delegation_group="support-team",
    )
    with pytest.raises(TokenError):
        verify_token(token)

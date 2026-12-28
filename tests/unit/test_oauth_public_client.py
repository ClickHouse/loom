# ruff: noqa: F811 — the fixtures are imported and named in signatures
"""A public client at the authorization server: a client that presents the https URL of its
client ID metadata document as its `client_id` and holds no key. The person signs in, is
shown what the bot their own org registers the URL to would read as them, and Approve
records exactly that and sends the client a code it redeems with its PKCE verifier alone
for a token that reads as the person. A URL no org registers is never fetched, another
org's registration is never used, and nothing is recorded or sent before Approve."""

from __future__ import annotations

import base64
import hashlib
import re
from typing import Any
from unittest.mock import AsyncMock
from urllib.parse import parse_qs, urlsplit

import jwt as pyjwt
import pytest
from fastapi.testclient import TestClient

from server.auth import (
    authz,
    client_metadata,
    consent,
    fail_closed,
    login,
    machines,
    oauth,
    scim,
    tenancy,
)
from server.auth.jwt import AuthInfo, verify_token
from server.core import instances
from server.core.errors import BackendUnavailableError, OrgSuspendedError, WrongCellError
from server.observability import metrics
from server.operations.base import Role
from server.settings import settings
from tests.unit.oauth_store_fake import MemoryOAuthStore, oauth_app
from tests.unit.test_consent import Store, revoked, store  # noqa: F401 — the fixtures

pytestmark = pytest.mark.usefixtures("revoked", "auth_attempts")

BASE = "https://loom.example.com"
URL = "https://notes.example.com/oauth/client.json"
RETURN = "https://notes.example.com/callback"
VERIFIER = "v" * 43
CHALLENGE = base64.urlsafe_b64encode(hashlib.sha256(VERIFIER.encode()).digest()).decode()[:-1]
PEOPLE = {
    "ada": ("ada", "acme", ["ada"], ["writer"]),
    "bob": ("bob", "globex", ["bob"], ["writer"]),
    "cy": ("cy", "initech", ["cy"], ["writer"]),
}


def _bot(name: str, org: str, roles: list[tuple[str, str]]) -> dict[str, Any]:
    return {
        "name": name,
        "org": org,
        "ns_roles": roles,
        "public_client": True,
        "client_id_url": URL,
        "delegation": "",
        "redirect_uris": [],
        "public_keys": "",
    }


class Site:
    """Each org's registration of the client, what each person reads themself, the
    document's fetches, and what the page and the token endpoint counted."""

    def __init__(self) -> None:
        self.registered: dict[str, dict[str, Any]] = {
            "acme": _bot(
                "notes", "acme", [("support", "writer"), ("secret", "viewer"), ("faq", "viewer")]
            ),
            "globex": _bot("scribe", "globex", [("sales", "viewer")]),
        }
        self.own: dict[str, dict[str, str]] = {
            "ada": {"support": "writer", "faq": "admin"},
            "bob": {"sales": "viewer"},
            "cy": {"support": "writer"},
        }
        self.fetches = 0
        self.unreadable = False
        self.registry_fails = False
        self.inactive: set[str] = set()
        self.outcomes: list[str] = []
        self.document: dict[str, Any] = {
            "client_id": URL,
            "client_name": "Acme Notes",
            "redirect_uris": [RETURN, "http://127.0.0.1/callback"],
        }


@pytest.fixture
def site(monkeypatch: pytest.MonkeyPatch, store: Store) -> Site:
    """A password deployment with delegation on, the client's host allowlisted, `notes`
    registered in acme on support, secret and faq (ada reads secret nowhere herself) and
    `scribe` in globex; initech registers none."""
    s = Site()

    async def fetch(url: str, host: str) -> tuple[object, str]:
        s.fetches += 1
        return dict(s.document), "max-age=600"

    async def by_client_id_url(org: str, url: str) -> dict[str, Any] | None:
        if s.registry_fails:
            raise BackendUnavailableError("registry away", operation="bots")
        bot = s.registered.get(org)
        return bot if bot is not None and bot["client_id_url"] == url else None

    async def registered(url: str) -> bool:
        return any(b["client_id_url"] == url for b in s.registered.values())

    async def live_roles(m: Any) -> list[tuple[str, str]]:
        return list(m["ns_roles"])

    async def verdict(
        self: authz.CachedGate, auth: AuthInfo, ns: str, role: Role, **_: bool
    ) -> bool | None:
        if s.unreadable:
            fail_closed.note_unreadable()
            return None
        held = s.own.get(auth.subject, {}).get(ns)
        return held is not None and Role[held.upper()] >= role

    async def credentials(identifier: str, password: str, **_: Any) -> Any:
        return PEOPLE.get(identifier) if password == "pw" else None

    async def account_active(org: str, person: str) -> bool:
        return person not in s.inactive

    monkeypatch.setattr(settings, "auth_required", True)
    monkeypatch.setattr(settings, "oauth_login_provider", "password")
    monkeypatch.setattr(settings, "oauth_issuer", BASE)
    monkeypatch.setattr(settings, "auth_delegation_enabled", True)
    monkeypatch.setattr(settings, "outbound_hosts_allowlist", "notes.example.com")
    monkeypatch.setattr(oauth, "store", MemoryOAuthStore())
    monkeypatch.setattr(oauth, "host_connection", AsyncMock(return_value=None))
    monkeypatch.setattr(client_metadata, "_fetch", fetch)
    monkeypatch.setattr(machines, "by_client_id_url", by_client_id_url)
    monkeypatch.setattr(machines, "client_id_url_registered", registered)
    monkeypatch.setattr(instances, "fleet_at_cached", AsyncMock(return_value=True))
    monkeypatch.setattr(machines, "live_roles", live_roles)
    monkeypatch.setattr(authz.CachedGate, "_verdict", verdict)
    monkeypatch.setattr(tenancy, "acted_for_and_held", AsyncMock())
    monkeypatch.setattr(login, "resolve_user_credentials", credentials)
    monkeypatch.setattr(login, "sso_only_refusal", AsyncMock(return_value=""))
    monkeypatch.setattr(scim, "refuses_subject", AsyncMock(return_value=False))
    monkeypatch.setattr(consent, "creator_account_active", account_active)
    monkeypatch.setattr(metrics, "record_delegation", lambda *, outcome: s.outcomes.append(outcome))
    client_metadata.forget()
    yield s
    client_metadata.forget()


def _client() -> TestClient:
    return TestClient(oauth_app(), base_url=BASE, follow_redirects=False)


def _params(**over: str) -> dict[str, str]:
    return {
        "response_type": "code",
        "client_id": URL,
        "redirect_uri": RETURN,
        "code_challenge": CHALLENGE,
        "code_challenge_method": "S256",
        "state": "st-1",
        **over,
    }


def _sign_in(client: TestClient, who: str = "ada", **over: str) -> Any:
    form = {k: v for k, v in _params(**over).items() if k != "response_type"}
    return client.post("/oauth/authorize", data={**form, "identifier": who, "password": "pw"})


def _ticket(page: Any) -> str:
    found = re.search(r'name="ticket" value="([^"]+)"', page.text)
    assert found is not None, page.text
    return found.group(1)


def _decide(client: TestClient, ticket: str, decision: str = "approve") -> Any:
    return client.post("/oauth/authorize/approve", data={"ticket": ticket, "decision": decision})


def _code(answer: Any) -> str:
    assert answer.status_code == 302, answer.text
    sent = urlsplit(answer.headers["location"])
    assert f"{sent.scheme}://{sent.netloc}{sent.path}" == RETURN
    query = parse_qs(sent.query)
    assert query["state"] == ["st-1"] and query["iss"] == [BASE]
    return query["code"][0]


def _redeem(client: TestClient, code: str, **over: str) -> Any:
    form = {
        "grant_type": "authorization_code",
        "client_id": URL,
        "code": code,
        "redirect_uri": RETURN,
        "code_verifier": VERIFIER,
        **over,
    }
    return client.post("/oauth/token", data=form)


def _approved(client: TestClient, who: str = "ada") -> str:
    return _code(_decide(client, _ticket(_sign_in(client, who))))


def _consents(store: Store) -> list[dict[str, Any]]:
    return store._final()


def test_a_person_approves_what_they_were_shown_and_the_client_reads_as_them(
    site: Site, store: Store
) -> None:
    client = _client()
    form = client.get("/oauth/authorize", params=_params())
    assert form.status_code == 200 and 'name="password"' in form.text
    page = _sign_in(client)
    assert page.status_code == 200
    text = page.text
    assert "Let <b>notes</b> act as you?" in text and "<b>notes</b> of acme" in text
    assert "<td>support</td><td>writer</td>" in text and "<td>faq</td><td>viewer</td>" in text
    # A namespace ada does not read herself is neither shown nor counted.
    assert "secret" not in text
    assert "Through the client at <b>notes.example.com</b>" in text
    assert 'action="/oauth/authorize/approve"' in text
    assert _consents(store) == []  # nothing before Approve

    code = _code(_decide(client, _ticket(page)))
    [row] = _consents(store)
    assert (row["bot_id"], row["person_id"]) == ("notes", "ada")
    assert sorted(map(tuple, row["ns_roles"])) == [("faq", "viewer"), ("support", "writer")]
    assert site.outcomes == ["approved"]
    [approval] = [kw["subject"] for event, kw in store.log if event == "auth.connect_approved"]
    assert approval["bot"] == "notes" and "roles" not in approval
    assert sorted(map(tuple, approval["ns_roles"])) == [("faq", "viewer"), ("support", "writer")]

    r = _redeem(client, code)
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["refresh_token"]  # a session of its own: test_oauth_public_client_refresh.py
    claims = pyjwt.decode(body["access_token"], options={"verify_signature": False})
    assert (claims["sub"], claims["act"]) == ("ada", {"sub": "sa:notes"})
    assert claims["ns_roles"] == {"support": "writer", "faq": "viewer"}
    auth = verify_token(body["access_token"])
    assert (auth.subject, auth.act, auth.org) == ("ada", "sa:notes", "acme")
    assert auth.credential_kind == "public_client"
    # One document fetch, at the form; the sign-in read the kept document.
    assert site.fetches == 1


def test_a_code_is_redeemed_once_by_its_client_with_its_verifier(site: Site) -> None:
    client = _client()
    code = _approved(client)
    for wrong in (
        {"code_verifier": "w" * 43},
        {"redirect_uri": RETURN + "/other"},
        {"client_id": URL + "/"},
    ):
        assert _redeem(client, code, **wrong).json()["error"] in ("invalid_grant", "invalid_client")
    assert _redeem(client, code).status_code == 200  # the refusals spent nothing
    again = _redeem(client, code)
    assert (again.status_code, again.json()["error"]) == (400, "invalid_grant")


def test_a_code_no_approval_sent_is_refused_uncounted(site: Site) -> None:
    """Fails when a code whose signature does not verify is counted in
    `loom.auth.delegation`: a public client proves no key, so any caller could raise the
    refusals' count, and its alert, at will. A real code refused past its signature is
    counted."""
    client = _client()
    for forged in ("garbage", "a.b.c", ""):
        r = _redeem(client, forged)
        assert (r.status_code, r.json()["error"]) == (400, "invalid_grant")
    assert site.outcomes == []
    code = _approved(client)
    assert _redeem(client, code, code_verifier="w" * 43).json()["error"] == "invalid_grant"
    assert site.outcomes == ["approved", "refused"]


def test_a_dynamic_clients_token_reads_as_the_person_with_no_act(site: Site) -> None:
    """Fails when a dynamically registered client takes the public client's path: its token
    is the person's own, with no bot acting and no consent behind it."""
    client = _client()
    registered = client.post("/oauth/register", json={"redirect_uris": [RETURN]})
    client_id = registered.json()["client_id"]
    code = _code(_sign_in(client, client_id=client_id))
    r = _redeem(client, code, client_id=client_id)
    assert r.status_code == 200, r.text
    claims = pyjwt.decode(r.json()["access_token"], options={"verify_signature": False})
    assert claims["sub"] == "ada" and "act" not in claims and "delegation_id" not in claims
    auth = verify_token(r.json()["access_token"])
    assert auth.subject == "ada" and not auth.act
    assert site.fetches == 0 and site.outcomes == []


async def test_a_public_clients_code_is_no_code_the_dynamic_clients_redemption_takes(
    site: Site,
) -> None:
    """Fails when a build that knows only dynamic clients could redeem the code: it would
    mint a token that reads as the person with no consent behind it."""
    code = _approved(_client())
    assert await oauth.store.take_code(code, URL, lambda g: True) is None
    assert oauth.store.records("code") == {}  # type: ignore[attr-defined]
    r = _redeem(_client(), code, client_id="dynamic-client")
    assert r.json()["error"] == "invalid_grant"


def test_a_url_no_org_registers_is_never_fetched(site: Site) -> None:
    other = "https://elsewhere.example.com/client.json"
    r = _client().get("/oauth/authorize", params=_params(client_id=other))
    assert r.status_code == 400 and r.json()["error"] == "invalid_client"
    assert site.fetches == 0


def test_a_refused_document_is_an_invalid_client_with_its_reason(site: Site) -> None:
    site.document["client_secret"] = "s"
    r = _client().get("/oauth/authorize", params=_params())
    assert r.json()["error"] == "invalid_client"
    assert "client secret" in r.json()["error_description"]


@pytest.mark.parametrize(
    ("redirect_uri", "ok"),
    [
        (RETURN, True),
        ("http://127.0.0.1:53111/callback", True),
        ("https://notes.example.com:8443/callback", False),
        ("https://evil.example.com/callback", False),
    ],
)
def test_the_redirect_uri_is_the_documents_or_a_loopback_one_on_another_port(
    site: Site, redirect_uri: str, ok: bool
) -> None:
    r = _client().get("/oauth/authorize", params=_params(redirect_uri=redirect_uri))
    if ok:
        assert r.status_code == 200
    else:
        assert r.json()["error"] == "invalid_redirect_uri"


def test_each_person_sees_the_bot_their_own_org_registers_and_no_other(
    site: Site, store: Store
) -> None:
    """Fails when a person of an org that registers the client under another bot, or none,
    is shown or bound to another org's bot."""
    bob = _sign_in(_client(), "bob")
    assert "<b>scribe</b> of globex" in bob.text
    assert "<b>notes</b>" not in bob.text and "acme" not in bob.text
    assert "<td>sales</td><td>viewer</td>" in bob.text
    cy = _sign_in(_client(), "cy")
    assert cy.status_code == 403 and "not registered in your org" in cy.text
    assert "acme" not in cy.text and "globex" not in cy.text and 'name="ticket"' not in cy.text
    _code(_decide(_client(), _ticket(bob)))
    [row] = _consents(store)
    assert (row["org"], row["bot_id"], row["person_id"]) == ("globex", "scribe", "bob")


def test_a_deny_records_nothing_and_tells_the_client(site: Site, store: Store) -> None:
    client = _client()
    r = _decide(client, _ticket(_sign_in(client)), "deny")
    query = parse_qs(urlsplit(r.headers["location"]).query)
    assert query["error"] == ["access_denied"] and query["iss"] == [BASE]
    assert _consents(store) == [] and site.outcomes == ["denied"]
    assert [e for e, _ in store.log if e == "auth.connect_denied"] == ["auth.connect_denied"]


@pytest.mark.parametrize("change", ["disabled", "moved"])
def test_a_registration_that_changed_after_the_page_records_nothing(
    site: Site, store: Store, change: str
) -> None:
    client = _client()
    ticket = _ticket(_sign_in(client))
    if change == "disabled":
        del site.registered["acme"]
    else:
        site.registered["acme"] = _bot("notes2", "acme", [("support", "writer")])
    r = _decide(client, ticket)
    assert r.status_code == 400 and "expired" in r.text
    assert _consents(store) == []


def test_a_grant_gained_after_the_page_is_not_recorded(site: Site, store: Store) -> None:
    client = _client()
    site.own["ada"] = {"support": "writer"}
    page = _sign_in(client)
    assert "faq" not in page.text
    site.own["ada"]["faq"] = "admin"
    _code(_decide(client, _ticket(page)))
    [row] = _consents(store)
    assert [tuple(p) for p in row["ns_roles"]] == [("support", "writer")]


def test_nothing_to_approve_shows_no_form(site: Site) -> None:
    site.own["ada"] = {}
    page = _sign_in(_client())
    assert "Nothing to approve" in page.text and 'name="ticket"' not in page.text


def test_an_unreadable_offer_answers_503_and_keeps_no_ticket(site: Site) -> None:
    site.unreadable = True
    page = _sign_in(_client())
    assert page.status_code == 503 and 'name="ticket"' not in page.text
    assert oauth.store.records("pending") == {}  # type: ignore[attr-defined]


def test_an_approval_that_could_not_be_recorded_can_be_sent_again(
    site: Site, store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = _client()
    ticket = _ticket(_sign_in(client))
    real = store.insert

    async def failing(*a: Any, **k: Any) -> None:
        raise BackendUnavailableError("ClickHouse away", operation="consent")

    monkeypatch.setattr(store, "insert", failing)
    r = _decide(client, ticket)
    assert r.status_code == 503 and "submit your choice again" in r.text
    assert _consents(store) == []
    monkeypatch.setattr(store, "insert", real)
    _code(_decide(client, ticket))
    assert len(_consents(store)) == 1


def test_an_approval_whose_code_was_not_signed_says_so_and_is_sent_again(
    site: Site, store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when an approval recorded with no code signed tells the person nothing was
    recorded, or spends the ticket the same choice is sent again with."""
    client = _client()
    ticket = _ticket(_sign_in(client))
    signed = consent._public_code

    def unsigned(*a: Any, **k: Any) -> str:
        raise RuntimeError("keyring away")

    monkeypatch.setattr(consent, "_public_code", unsigned)
    r = _decide(client, ticket)
    assert r.status_code == 503 and "Approved, but the client was not told" in r.text
    assert len(_consents(store)) == 1
    monkeypatch.setattr(consent, "_public_code", signed)
    _code(_decide(client, ticket))
    assert len(_consents(store)) == 1  # the same consent, renewed


@pytest.mark.parametrize(
    ("refusal", "status", "heading"),
    [
        (OrgSuspendedError("acme", "suspended"), 403, "This organization is suspended"),
        (WrongCellError("acme", cell="eu-1"), 409, "This approval is not served here"),
    ],
)
def test_an_org_refused_after_the_page_records_and_sends_nothing(
    site: Site,
    store: Store,
    monkeypatch: pytest.MonkeyPatch,
    refusal: Exception,
    status: int,
    heading: str,
) -> None:
    """Fails when an Approve or a Deny sent after the person's org was suspended, or moved
    to another cell, writes a consent or an audit row in it, or names the other cell."""
    client = _client()
    ticket = _ticket(_sign_in(client))
    asked: list[tuple[str, Any]] = []

    async def refused(org: str, auth: Any) -> None:
        asked.append((org, auth))
        raise refusal

    monkeypatch.setattr(tenancy, "ensure_held", refused)
    for decision in ("approve", "deny"):
        r = _decide(client, ticket, decision)
        assert r.status_code == status and heading in r.text and "eu-1" not in r.text
    assert asked == [("acme", None), ("acme", None)]
    assert _consents(store) == [] and site.outcomes == []
    assert [e for e, _ in store.log if e.startswith("auth.connect_")] == []


def test_an_unread_registration_at_the_authorization_answers_503(site: Site, monkeypatch) -> None:
    monkeypatch.setattr(
        machines,
        "client_id_url_registered",
        AsyncMock(side_effect=BackendUnavailableError("away", operation="bots")),
    )
    r = _client().get("/oauth/authorize", params=_params())
    assert r.status_code == 503 and site.fetches == 0


def test_with_delegation_off_a_public_client_is_unauthorized(site: Site, monkeypatch) -> None:
    monkeypatch.setattr(settings, "auth_delegation_enabled", False)
    r = _client().get("/oauth/authorize", params=_params())
    assert r.json()["error"] == "unauthorized_client" and site.fetches == 0


@pytest.mark.parametrize("ended", ["disabled", "account"])
def test_a_client_whose_bot_or_person_ended_gets_no_token(site: Site, ended: str) -> None:
    client = _client()
    code = _approved(client)
    if ended == "disabled":
        del site.registered["acme"]
    else:
        site.inactive.add("ada")
    r = _redeem(client, code)
    assert r.status_code == 400 and r.json()["error"] == "invalid_grant"


def test_a_revoked_consent_gets_no_token(site: Site, store: Store) -> None:
    client = _client()
    code = _approved(client)
    for row in store.rows:
        row["revoked"] = 1
    assert _redeem(client, code).json()["error"] == "invalid_grant"


def test_an_unreadable_consent_store_answers_503(site: Site, store: Store) -> None:
    client = _client()
    code = _approved(client)
    store.fail_reads = True
    r = _redeem(client, code)
    assert r.status_code == 503
    store.fail_reads = False
    assert _redeem(client, code).status_code == 200  # the 503 spent nothing


async def test_an_identity_provider_sign_in_shows_the_same_page_before_any_code(
    site: Site, store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the identity provider's callback sends a public client a code without the
    person's Approve, or keeps the provider's token for a session no one refreshes."""
    monkeypatch.setattr(settings, "oauth_login_provider", "oidc")
    started = AsyncMock(return_value=oauth.html_page("idp", "to the idp"))
    monkeypatch.setattr(oauth, "start_oidc_login", started)
    assert _client().get("/oauth/authorize", params=_params()).status_code == 200
    (kind, _address), pending = started.await_args.args, started.await_args.kwargs
    assert kind == "mcp" and pending["client_id"] == URL
    assert not oauth.refreshes("mcp", {"client_id": URL})
    revoked_upstream = AsyncMock()
    monkeypatch.setattr(oauth, "revoke_at", revoked_upstream)
    page = await oauth._connect_consent(
        {"kind": "mcp", **pending},
        PEOPLE["ada"],
        "upstream-token",
        verified_email="ada@example.com",
    )
    assert page.status_code == 200 and b"Signed in as <b>ada@example.com</b>" in page.body
    assert b'action="/oauth/authorize/approve"' in page.body and b"code=" not in page.body
    revoked_upstream.assert_awaited_once()
    assert _consents(store) == []

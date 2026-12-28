"""The tracker client's app client credentials over a mock transport: one token minted with
the read scope alone, kept in this process until a day before it expires and keyed by the
org and the credentials, refused when it grants more, dropped when the tracker refuses it,
and never shown in a repr, an error or a log record. Every id, secret and token is made up
here."""

from __future__ import annotations

import asyncio
import base64
import json
import logging
from types import SimpleNamespace
from typing import Any
from urllib.parse import parse_qs

import httpx
import pytest

from server.clients import linear, upstream_draw
from server.core import ttl_cache

CLIENT_ID = "app-client-id"
SECRET = "app-client-secret-one"
APP = json.dumps({"client_id": CLIENT_ID, "client_secret": SECRET})
ROTATED = json.dumps({"client_id": CLIENT_ID, "client_secret": "app-client-secret-two"})


class _Tracker:
    """The token endpoint and the GraphQL API: each mint answers a new token."""

    def __init__(self) -> None:
        self.mints: list[httpx.Request] = []
        self.calls: list[httpx.Request] = []
        self.answer: dict[str, Any] = {
            "token_type": "Bearer",
            "expires_in": 2_591_999,
            "scope": "read",
        }
        self.mint_status = 200
        self.refuse_calls = False

    def __call__(self, request: httpx.Request) -> httpx.Response:
        if request.url.path == "/oauth/token":
            self.mints.append(request)
            if 300 <= self.mint_status < 400:
                moved = {"Location": "https://api.linear.app/oauth/elsewhere"}
                return httpx.Response(self.mint_status, headers=moved)
            if self.mint_status != 200:
                return httpx.Response(self.mint_status, json={"error": "invalid_client"})
            token = f"minted-token-{len(self.mints)}"
            return httpx.Response(200, json={"access_token": token, **self.answer})
        self.calls.append(request)
        if self.refuse_calls:
            error = {
                "message": "Authentication required",
                "extensions": {"type": "authentication error"},
            }
            return httpx.Response(401, json={"errors": [error], "data": None})
        return httpx.Response(200, json={"data": {"organization": {"id": "tracker-org"}}})


@pytest.fixture
def tracker(monkeypatch: pytest.MonkeyPatch) -> _Tracker:
    fake = _Tracker()
    # The client follows redirects unless a request says otherwise, as the shared one does.
    client = httpx.AsyncClient(transport=httpx.MockTransport(fake), follow_redirects=True)
    monkeypatch.setattr(linear, "get_client", lambda: client)
    return fake


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    """The cache's clock and the mint's, moved by the test."""
    now = [1_000.0]
    fake = SimpleNamespace(monotonic=lambda: now[0])
    monkeypatch.setattr(ttl_cache, "time", fake)
    monkeypatch.setattr(linear, "time", fake)
    return now


async def _org_id(org: str, credential: str) -> str:
    with upstream_draw.scope(
        org, "sync", credential_id=f"source:{org}", upstream="test", principal="sync"
    ):
        return await linear.organization_id(credential)


def _ask(org: str = "acme", credential: str = APP) -> str:
    return asyncio.run(_org_id(org, credential))


def _refusal(org: str = "acme", credential: str = APP) -> linear.LinearError:
    with pytest.raises(linear.LinearError) as e:
        _ask(org, credential)
    return e.value


def test_a_token_is_minted_once_and_sent_as_a_bearer(tracker: _Tracker) -> None:
    assert _ask() == "tracker-org"
    assert _ask() == "tracker-org"
    [mint] = tracker.mints
    assert str(mint.url) == "https://api.linear.app/oauth/token" and mint.method == "POST"
    assert parse_qs(mint.content.decode()) == {
        "grant_type": ["client_credentials"],
        "scope": ["read"],
    }
    basic = base64.b64encode(f"{CLIENT_ID}:{SECRET}".encode()).decode()
    assert mint.headers["authorization"] == f"Basic {basic}"
    assert [r.headers["authorization"] for r in tracker.calls] == ["Bearer minted-token-1"] * 2
    # The secret goes to the token endpoint alone.
    assert not any(SECRET in r.content.decode() + str(r.headers) for r in tracker.calls)


def test_concurrent_requests_join_one_mint(tracker: _Tracker) -> None:
    async def _many() -> list[str]:
        return await asyncio.gather(*(_org_id("acme", APP) for _ in range(5)))

    assert asyncio.run(_many()) == ["tracker-org"] * 5
    assert len(tracker.mints) == 1 and len(tracker.calls) == 5


def test_two_orgs_holding_one_app_never_share_its_token(tracker: _Tracker) -> None:
    _ask("acme")
    _ask("globex")
    _ask("acme")
    assert len(tracker.mints) == 2
    sent = [r.headers["authorization"] for r in tracker.calls]
    assert sent == ["Bearer minted-token-1", "Bearer minted-token-2", "Bearer minted-token-1"]


def test_a_rotated_secret_mints_anew(tracker: _Tracker) -> None:
    _ask(credential=APP)
    _ask(credential=ROTATED)
    assert len(tracker.mints) == 2
    assert tracker.calls[-1].headers["authorization"] == "Bearer minted-token-2"


@pytest.mark.parametrize(
    ("expires_in", "kept"),
    [(2_592_000, 2_505_600), (3_600, 1_800), (None, 3_600), (90, 60)],
    ids=["thirty-days", "an-hour", "unstated", "ninety-seconds"],
)
def test_a_token_is_kept_until_a_day_before_it_expires_or_half_its_life(
    tracker: _Tracker, clock: list[float], expires_in: int | None, kept: int
) -> None:
    if expires_in is None:
        del tracker.answer["expires_in"]
    else:
        tracker.answer["expires_in"] = expires_in
    _ask()
    clock[0] += kept - 1
    _ask()
    assert len(tracker.mints) == 1
    clock[0] += 1
    _ask()
    assert len(tracker.mints) == 2


@pytest.mark.parametrize(
    "scope",
    ["read,write", "read,", "read write", ["read", "admin"], "write", "", None, ["read", 1]],
    ids=["comma", "trailing-comma", "space", "list", "write", "empty", "missing", "not-strings"],
)
def test_a_token_granted_anything_but_read_alone_is_refused(tracker: _Tracker, scope: Any) -> None:
    if scope is None:
        del tracker.answer["scope"]
    else:
        tracker.answer["scope"] = scope
    e = _refusal()
    assert isinstance(e, linear.CredentialRefused) and e.reason == "not_read_only"
    assert tracker.calls == []
    # Nothing was kept: the next request mints again and is checked again.
    _refusal()
    assert len(tracker.mints) == 2


@pytest.mark.parametrize("scope", ["read", ["read"], " read\n"])
def test_the_read_scope_alone_is_accepted_in_any_form(tracker: _Tracker, scope: Any) -> None:
    tracker.answer["scope"] = scope
    assert _ask() == "tracker-org"


@pytest.mark.parametrize("status", [400, 401])
def test_a_refused_mint_is_the_credential_s_refusal(tracker: _Tracker, status: int) -> None:
    tracker.mint_status = status
    e = _refusal()
    assert isinstance(e, linear.CredentialRefused) and e.reason == "token_refused"
    assert e.status == status and tracker.calls == []


def test_the_mint_follows_no_redirect(tracker: _Tracker) -> None:
    tracker.mint_status = 302
    e = _refusal()
    assert type(e) is linear.LinearError and e.reason == "http_302"
    assert len(tracker.mints) == 1 and tracker.calls == []


def test_a_token_the_tracker_refuses_is_minted_again(tracker: _Tracker) -> None:
    _ask()
    tracker.refuse_calls = True
    assert isinstance(_refusal(), linear.CredentialRefused)
    tracker.refuse_calls = False
    _ask()
    assert len(tracker.mints) == 2
    assert tracker.calls[-1].headers["authorization"] == "Bearer minted-token-2"


def test_the_token_and_the_secret_never_show(
    tracker: _Tracker, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    _ask()
    app = linear.client_credentials(APP)
    assert app is not None
    token = asyncio.run(linear.app_token("acme", app))
    assert token.value == "minted-token-1"
    tracker.refuse_calls = True
    refused = _refusal()
    tracker.refuse_calls, tracker.mint_status = False, 401
    minted = _refusal("globex")
    shown = [repr(app), repr(token), str(refused), str(minted), repr(refused), repr(minted)]
    shown += [r.getMessage() for r in caplog.records]
    assert not any(SECRET in s or "minted-token" in s for s in shown)


def test_the_operator_feed_never_mints(tracker: _Tracker) -> None:
    with pytest.raises(linear.CredentialRefused) as e:
        asyncio.run(
            linear.graphql_undrawn(APP, "query { viewer { id } }", {}, "feed", max_bytes=1024)
        )
    assert e.value.reason == "app_credentials_need_a_source"
    assert tracker.mints == [] and tracker.calls == []


@pytest.mark.parametrize(
    "credential",
    [
        json.dumps({"client_id": CLIENT_ID, "client_secret": SECRET, "scope": "read"}),
        json.dumps({"client_id": CLIENT_ID}),
        json.dumps({"client_id": "", "client_secret": SECRET}),
        json.dumps({"client_id": CLIENT_ID, "client_secret": ""}),
        json.dumps({"client_id": CLIENT_ID, "client_secret": "s" * 257}),
        json.dumps({"client_id": "id:with-colon", "client_secret": SECRET}),
        json.dumps({"client_id": "id with space", "client_secret": SECRET}),
        json.dumps({"client_id": 12345, "client_secret": SECRET}),
        json.dumps([CLIENT_ID, SECRET]),
        "lin_api_unit-test-key",
        "{not json",
    ],
    ids=[
        "extra-key",
        "no-secret",
        "empty-id",
        "empty-secret",
        "long-secret",
        "colon",
        "space",
        "number",
        "list",
        "api-key",
        "not-json",
    ],
)
def test_client_credentials_are_exactly_the_two_fields(credential: str) -> None:
    assert linear.client_credentials(credential) is None


def test_client_credentials_read_a_pasted_object() -> None:
    pasted = "\n  " + json.dumps({"client_secret": "s" * 256, "client_id": CLIENT_ID}) + "\n"
    found = linear.client_credentials(pasted)
    assert found is not None and (found.client_id, found.secret) == (CLIENT_ID, "s" * 256)


def test_a_json_credential_that_is_no_app_s_is_never_sent(tracker: _Tracker) -> None:
    e = _refusal(credential=json.dumps({"client_id": CLIENT_ID}))
    assert isinstance(e, linear.CredentialRefused) and e.reason == "not_client_credentials"
    assert tracker.mints == [] and tracker.calls == []


def test_a_minted_token_that_cannot_be_a_header_is_never_sent(
    tracker: _Tracker, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setitem(tracker.answer, "access_token", "two words")
    e = _refusal()
    assert type(e) is linear.LinearError and e.reason == "not_a_token"
    assert tracker.calls == []

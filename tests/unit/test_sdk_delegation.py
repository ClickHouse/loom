"""The SDK's delegation helper: what `token_for` and `redeem` send to the token endpoint,
what they keep in the grant store, and when the bot must show the person a link."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import logging
import sys
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import httpx
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "sdk" / "python"))

from loom import Agent, DelegationClient, DelegationRequired, MemoryGrantStore, delegation
from loom.errors import AuthInvalid, BackendUnavailable, NotAppliedError
from loom.machine import MachineLogin

SERVER = "https://loom.example"
RETURN = "https://bot.example/loom/return"
PERSON = "ada@example.com"


class Endpoint:
    """The token endpoint: records each form and answers the next queued reply."""

    def __init__(self) -> None:
        self.sent: list[dict[str, str]] = []
        self.replies: list[httpx.Response] = []

    def __call__(self, url: str, *, data: dict[str, str], timeout: float) -> httpx.Response:
        assert url == f"{SERVER}/oauth/token"
        self.sent.append(dict(data))
        return self.replies.pop(0)

    def answers(self, status: int, body: dict[str, Any]) -> None:
        self.replies.append(httpx.Response(status, json=body))


@pytest.fixture
def endpoint(monkeypatch) -> Endpoint:
    e = Endpoint()
    monkeypatch.setattr(delegation.httpx, "post", e)
    return e


@pytest.fixture
def agent(monkeypatch) -> Iterator[Agent]:
    a = Agent(org="acme", namespace="support", agent="triage", base_url=SERVER, api_key="k")
    login = MachineLogin(SERVER, "triage-bot", key_source=("LOOM_CLIENT_KEY", "unused"))
    monkeypatch.setattr(login, "client_assertion", lambda: "key-proof")
    a.transport._auth = login
    yield a
    asyncio.run(a.close())


@pytest.fixture
def links(agent, monkeypatch) -> list[dict[str, Any]]:
    asked: list[dict[str, Any]] = []

    async def consent_link(body: dict[str, Any]) -> dict[str, Any]:
        asked.append(body)
        return {"url": f"{SERVER}/oauth/delegate?state=s{len(asked)}", "expires_at": "-"}

    monkeypatch.setattr(agent.client.delegation, "consent_link", consent_link)
    return asked


def _challenge(verifier: str) -> str:
    digest = hashlib.sha256(verifier.encode()).digest()
    return base64.urlsafe_b64encode(digest).rstrip(b"=").decode()


def _client(agent: Agent, store: MemoryGrantStore | None = None) -> DelegationClient:
    return DelegationClient(agent, store=store or MemoryGrantStore(), return_url=RETURN)


def _issued(token: str = "at1", **more: Any) -> dict[str, Any]:
    return {
        "access_token": token,
        "token_type": "Bearer",
        "expires_in": 300,
        "consent_expires_at": "2027-01-20T00:00:00.000Z",
        **more,
    }


def test_a_person_with_no_grant_gets_a_link_for_the_stored_verifier(
    agent, endpoint, links, caplog
) -> None:
    store = MemoryGrantStore()
    client = DelegationClient(agent, store=store, return_url=RETURN)
    with caplog.at_level(logging.WARNING, logger="loom"):
        with pytest.raises(DelegationRequired) as first:
            asyncio.run(client.token_for(PERSON, client_state="thread-7"))
        with pytest.raises(DelegationRequired):
            asyncio.run(client.token_for(PERSON))
    verifier = store.get(f"verifier:{PERSON}")
    assert verifier and len(verifier) >= 43
    assert first.value.consent_link == f"{SERVER}/oauth/delegate?state=s1"
    assert links[0] == {
        "platform_user_hint": PERSON,
        "return_url": RETURN,
        "client_state": "thread-7",
        "code_challenge": _challenge(verifier),
    }
    # One verifier serves every link until a redemption uses it.
    assert links[1]["code_challenge"] == links[0]["code_challenge"]
    assert endpoint.sent == []
    warned = [r for r in caplog.records if "process's memory" in r.getMessage()]
    assert len(warned) == 1


def test_a_shared_store_warns_nothing(agent, endpoint, links, caplog) -> None:
    class Shared:
        def __init__(self) -> None:
            self.values: dict[str, str] = {}

        def get(self, key: str) -> str | None:
            return self.values.get(key)

        def put(self, key: str, value: str) -> None:
            self.values[key] = value

        def drop(self, key: str) -> None:
            self.values.pop(key, None)

    client = DelegationClient(agent, store=Shared(), return_url=RETURN)
    with caplog.at_level(logging.WARNING, logger="loom"), pytest.raises(DelegationRequired):
        asyncio.run(client.token_for(PERSON))
    assert not [r for r in caplog.records if "process's memory" in r.getMessage()]


def test_a_grant_is_exchanged_with_the_key_proof_and_the_link_fields(agent, endpoint) -> None:
    store = MemoryGrantStore()
    store.put(f"grant:{PERSON}", "grant-1")
    client = _client(agent, store)
    endpoint.answers(200, _issued())
    tok = asyncio.run(client.token_for(PERSON, client_state="thread-7"))
    [form] = endpoint.sent
    verifier = store.get(f"verifier:{PERSON}") or ""
    assert form == {
        "grant_type": "urn:ietf:params:oauth:grant-type:token-exchange",
        "client_id": "triage-bot",
        "actor_token": "key-proof",
        "actor_token_type": "urn:ietf:params:oauth:token-type:jwt",
        "subject_token": "grant-1",
        "subject_token_type": "urn:ietf:params:oauth:token-type:refresh_token",
        "consent_code_challenge": _challenge(verifier),
        "consent_return_url": RETURN,
        "consent_client_state": "thread-7",
    }
    assert tok.access_token == "at1" and tok.renewal_link == ""
    assert tok.consent_expires_at == "2027-01-20T00:00:00.000Z"


def test_the_token_is_reused_until_refused(agent, endpoint) -> None:
    store = MemoryGrantStore()
    store.put(f"grant:{PERSON}", "grant-1")
    client = _client(agent, store)
    endpoint.answers(200, _issued("at1"))
    endpoint.answers(200, _issued("at2"))
    first = asyncio.run(client.token_for(PERSON))
    assert asyncio.run(client.token_for(PERSON)) is first
    assert len(endpoint.sent) == 1
    # A call answered 401 for it: exchanged once more.
    assert asyncio.run(client.token_for(PERSON, refused="at1")).access_token == "at2"
    # A refusal of a token already replaced returns the new one.
    assert asyncio.run(client.token_for(PERSON, refused="at1")).access_token == "at2"
    assert len(endpoint.sent) == 2


def test_a_token_close_to_its_end_is_exchanged_again(agent, endpoint) -> None:
    store = MemoryGrantStore()
    store.put(f"grant:{PERSON}", "grant-1")
    client = _client(agent, store)
    endpoint.answers(200, {**_issued("at1"), "expires_in": 20})
    endpoint.answers(200, _issued("at2"))
    asyncio.run(client.token_for(PERSON))
    assert asyncio.run(client.token_for(PERSON)).access_token == "at2"


def test_a_re_signed_grant_and_a_renewal_link_are_kept(agent, endpoint) -> None:
    store = MemoryGrantStore()
    store.put(f"grant:{PERSON}", "grant-1")
    endpoint.answers(
        200, _issued(refresh_token="grant-2", renewal_link=f"{SERVER}/oauth/delegate?state=r")
    )
    tok = asyncio.run(_client(agent, store).token_for(PERSON))
    assert store.get(f"grant:{PERSON}") == "grant-2"
    assert tok.renewal_link.endswith("state=r")
    shown = repr(tok)
    assert "at1" not in shown and "state=r" not in shown


def test_a_consent_that_no_longer_holds_drops_the_grant_and_answers_the_link(
    agent, endpoint
) -> None:
    store = MemoryGrantStore()
    store.put(f"grant:{PERSON}", "grant-1")
    link = f"{SERVER}/oauth/delegate?state=again"
    endpoint.answers(
        400,
        {
            "error": "invalid_grant",
            "error_description": "the consent is not live",
            "reason": "delegation_required",
            "consent_link": link,
        },
    )
    with pytest.raises(DelegationRequired) as e:
        asyncio.run(_client(agent, store).token_for(PERSON))
    assert e.value.consent_link == link
    assert isinstance(e.value, AuthInvalid)
    assert store.get(f"grant:{PERSON}") is None


def test_a_plain_refusal_keeps_the_grant(agent, endpoint) -> None:
    store = MemoryGrantStore()
    store.put(f"grant:{PERSON}", "grant-1")
    endpoint.answers(400, {"error": "invalid_grant", "error_description": "not a grant"})
    with pytest.raises(AuthInvalid, match="invalid_grant not a grant") as e:
        asyncio.run(_client(agent, store).token_for(PERSON))
    assert not isinstance(e.value, DelegationRequired)
    assert store.get(f"grant:{PERSON}") == "grant-1"


def test_a_busy_server_is_retryable(agent, endpoint) -> None:
    store = MemoryGrantStore()
    store.put(f"grant:{PERSON}", "grant-1")
    endpoint.answers(503, {"error": "temporarily_unavailable"})
    with pytest.raises(BackendUnavailable):
        asyncio.run(_client(agent, store).token_for(PERSON))


def test_redeem_stores_the_grant_and_spends_the_verifier(agent, endpoint) -> None:
    store = MemoryGrantStore()
    store.put(f"verifier:{PERSON}", "v" * 64)
    client = _client(agent, store)
    endpoint.answers(200, _issued("at1", refresh_token="grant-1"))
    asyncio.run(client.redeem("code-1", person=PERSON))
    [form] = endpoint.sent
    assert form == {
        "grant_type": "authorization_code",
        "code": "code-1",
        "redirect_uri": RETURN,
        "code_verifier": "v" * 64,
        "client_id": "triage-bot",
        "client_assertion_type": "urn:ietf:params:oauth:client-assertion-type:jwt-bearer",
        "client_assertion": "key-proof",
    }
    assert store.get(f"grant:{PERSON}") == "grant-1"
    assert store.get(f"verifier:{PERSON}") is None
    # The redemption's own token is handed out first.
    assert asyncio.run(client.token_for(PERSON)).access_token == "at1"
    assert len(endpoint.sent) == 1


def test_a_consent_link_names_the_audiences_and_token_for_asks_for_the_one_it_binds(
    agent, endpoint, links
) -> None:
    client = _client(agent)
    url = asyncio.run(client.consent_link(PERSON, audiences=["group:eng", "everyone"]))
    assert url == f"{SERVER}/oauth/delegate?state=s1"
    assert links[0]["audiences"] == ["group:eng", "everyone"]
    with pytest.raises(DelegationRequired):
        asyncio.run(client.token_for(PERSON, audience="group:eng"))
    with pytest.raises(DelegationRequired):
        asyncio.run(client.token_for(PERSON))
    assert links[1]["audiences"] == ["group:eng"] and "audiences" not in links[2]
    assert endpoint.sent == []


def test_a_bound_token_is_asked_for_by_aud_principal_and_kept_per_audience(agent, endpoint) -> None:
    store = MemoryGrantStore()
    store.put(f"grant:{PERSON}", "grant-1")
    client = _client(agent, store)
    endpoint.answers(200, _issued("at-eng", aud_principal="group:eng"))
    endpoint.answers(200, _issued("at-ops", aud_principal="group:ops"))
    eng = asyncio.run(client.token_for(PERSON, audience="group:eng"))
    ops = asyncio.run(client.token_for(PERSON, audience="group:ops"))
    assert [f["aud_principal"] for f in endpoint.sent] == ["group:eng", "group:ops"]
    assert (eng.aud_principal, ops.aud_principal) == ("group:eng", "group:ops")
    assert asyncio.run(client.token_for(PERSON, audience="group:eng")) is eng
    assert len(endpoint.sent) == 2


def test_each_spelling_of_one_audience_shares_its_cached_token(agent, endpoint) -> None:
    store = MemoryGrantStore()
    store.put(f"grant:{PERSON}", "grant-1")
    client = _client(agent, store)
    endpoint.answers(200, _issued("at-eng", aud_principal="group:eng"))
    eng = asyncio.run(client.token_for(PERSON, audience=" Group:ENG "))
    assert asyncio.run(client.token_for(PERSON, audience="group:eng")) is eng
    assert [f["aud_principal"] for f in endpoint.sent] == ["group:eng"]


def test_a_consent_that_no_longer_holds_drops_the_token_of_every_audience(agent, endpoint) -> None:
    store = MemoryGrantStore()
    store.put(f"grant:{PERSON}", "grant-1")
    client = _client(agent, store)
    endpoint.answers(200, _issued("at-eng", aud_principal="group:eng"))
    endpoint.answers(400, {"error": "invalid_grant", "reason": "delegation_required"})
    endpoint.answers(200, _issued("at-eng-2", aud_principal="group:eng"))
    first = asyncio.run(client.token_for(PERSON, audience="group:eng"))
    with pytest.raises(DelegationRequired):
        asyncio.run(client.token_for(PERSON))
    store.put(f"grant:{PERSON}", "grant-1")  # the person approved again
    again = asyncio.run(client.token_for(PERSON, audience="group:eng"))
    assert first.access_token == "at-eng" and again.access_token == "at-eng-2"


def test_redeem_asks_for_the_audience_its_first_token_binds(agent, endpoint) -> None:
    store = MemoryGrantStore()
    store.put(f"verifier:{PERSON}", "v" * 64)
    client = _client(agent, store)
    endpoint.answers(200, _issued("at1", refresh_token="grant-1", aud_principal="everyone"))
    asyncio.run(client.redeem("code-1", person=PERSON, audience="everyone"))
    assert endpoint.sent[0]["aud_principal"] == "everyone"
    assert asyncio.run(client.token_for(PERSON, audience="everyone")).access_token == "at1"
    assert len(endpoint.sent) == 1


async def test_a_server_that_does_not_sign_the_audiences_refuses_the_link() -> None:
    """A server a release behind answers the link without the audiences it would sign:
    the link binds nothing, so it is never handed out."""

    def older(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/v1/delegation.consent_link"
        return httpx.Response(
            200, json={"url": f"{SERVER}/oauth/delegate?state=s1", "expires_at": "-"}
        )

    async with Agent(
        org="acme", namespace="support", agent="triage", base_url=SERVER, api_key="k"
    ) as a:
        a.transport._client = httpx.AsyncClient(
            base_url=SERVER, transport=httpx.MockTransport(older)
        )
        client = _client(a)
        with pytest.raises(NotAppliedError) as refused:
            await client.consent_link(PERSON, audiences=["group:eng"])
        assert refused.value.fields == ("audiences",)
        assert await client.consent_link(PERSON) == f"{SERVER}/oauth/delegate?state=s1"


def test_a_token_not_bound_to_the_audience_asked_is_refused_and_never_cached(
    agent, endpoint
) -> None:
    """A server a release behind ignores `aud_principal` and mints a token that reads as the
    person for any audience; one bound to another audience is no better. The re-signed
    grant is kept, neither token is, and a token bound to the audience in its parsed
    spelling is handed out."""
    store = MemoryGrantStore()
    store.put(f"grant:{PERSON}", "grant-1")
    client = _client(agent, store)
    endpoint.answers(200, _issued("at-any", refresh_token="grant-2"))
    endpoint.answers(200, _issued("at-all", aud_principal="everyone"))
    endpoint.answers(200, _issued("at-eng", aud_principal="group:eng"))
    for bound in ("no audience", "everyone"):
        with pytest.raises(NotAppliedError, match=f"bound to {bound}, not group:eng") as refused:
            asyncio.run(client.token_for(PERSON, audience="group:eng"))
        assert refused.value.fields == ("aud_principal",)
    assert store.get(f"grant:{PERSON}") == "grant-2"
    eng = asyncio.run(client.token_for(PERSON, audience=" Group:ENG "))
    assert (eng.access_token, eng.aud_principal) == ("at-eng", "group:eng")
    assert len(endpoint.sent) == 3


def test_a_redeemed_code_whose_token_is_not_bound_is_refused(agent, endpoint) -> None:
    store = MemoryGrantStore()
    store.put(f"verifier:{PERSON}", "v" * 64)
    client = _client(agent, store)
    endpoint.answers(200, _issued("at1", refresh_token="grant-1"))
    with pytest.raises(NotAppliedError):
        asyncio.run(client.redeem("code-1", person=PERSON, audience="everyone"))
    assert store.get(f"grant:{PERSON}") == "grant-1"
    endpoint.answers(200, _issued("at2", aud_principal="everyone"))
    assert asyncio.run(client.token_for(PERSON, audience="everyone")).access_token == "at2"


def test_redeem_with_no_pending_link_sends_nothing(agent, endpoint) -> None:
    with pytest.raises(AuthInvalid, match="shared GrantStore"):
        asyncio.run(_client(agent).redeem("code-1", person=PERSON))
    assert endpoint.sent == []


def test_no_return_url_is_refused_before_anything_is_sent(
    agent, endpoint, links, monkeypatch
) -> None:
    monkeypatch.delenv("LOOM_DELEGATION_RETURN_URL", raising=False)
    with pytest.raises(ValueError, match="LOOM_DELEGATION_RETURN_URL"):
        asyncio.run(DelegationClient(agent).token_for(PERSON))
    assert endpoint.sent == [] and links == []


def test_the_return_url_defaults_to_the_environment(agent, links, monkeypatch) -> None:
    assert isinstance(agent.delegation, DelegationClient)
    monkeypatch.setenv("LOOM_DELEGATION_RETURN_URL", RETURN)
    with pytest.raises(DelegationRequired):
        asyncio.run(DelegationClient(agent).token_for(PERSON))
    assert links[0]["return_url"] == RETURN


def test_a_bot_without_a_key_is_refused(endpoint, monkeypatch) -> None:
    a = Agent(org="acme", namespace="support", agent="triage", base_url=SERVER, api_key="k")
    try:
        with pytest.raises(AuthInvalid, match="LOOM_CLIENT_KEY"):
            asyncio.run(DelegationClient(a, return_url=RETURN).token_for(PERSON))
        a.transport._auth = MachineLogin(SERVER, "ci-bot")  # a workload token, no key
        with pytest.raises(AuthInvalid, match="LOOM_CLIENT_KEY"):
            asyncio.run(DelegationClient(a, return_url=RETURN).token_for(PERSON))
    finally:
        asyncio.run(a.close())
    assert endpoint.sent == []


def test_the_key_proof_is_signed_for_the_token_endpoint(monkeypatch) -> None:
    login = MachineLogin(SERVER, "triage-bot", key_source=("LOOM_CLIENT_KEY", "pem"))
    signed: list[tuple[str, bytes, str]] = []
    monkeypatch.setattr(login, "_audience_of_assertion", lambda: f"{SERVER}/oauth/token")
    monkeypatch.setattr(login, "_assertion", lambda *a: signed.append(a) or "proof")
    assert login.client_assertion() == "proof"
    assert signed == [(f"{SERVER}/oauth/token", b"pem", "LOOM_CLIENT_KEY")]
    with pytest.raises(AuthInvalid, match="needs the bot's key"):
        MachineLogin(SERVER, "ci-bot").client_assertion()

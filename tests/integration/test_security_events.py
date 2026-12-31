"""A session-revoked security event on the stores a server uses, through the real route in
this process: an event a configured transmitter signed for the email of a person of an org
it lists revokes the tokens and the sign-in sessions issued to that person before the
event, on the revocation list every replica loads. A token issued after it, another
person's, and those of a person of an org the transmitter does not list still serve."""

from __future__ import annotations

import time
import uuid
from datetime import UTC, datetime
from typing import Any

import httpx
import pytest

from tests.event_transmitter import EventTransmitter, fake_event_transmitter
from tests.integration._delegation import World
from tests.integration._delegation import world as world  # the fixture
from tests.integration._resources import register_rows, unique_org
from tests.integration.test_sender_constrained import served as served  # the fixture

pytestmark = pytest.mark.asyncio

AUDIENCE = "https://loom.example.com/v1/auth/security-events"


async def _signed_in_with_sso(w: World, org: str, email: str) -> None:
    """An account of `org` whose email single sign-on verified: the person an event of the
    org's transmitter may name."""
    now = datetime.now(UTC).replace(tzinfo=None, microsecond=0)
    row = {
        "org": org,
        "namespace": f"sso-{uuid.uuid4().hex[:6]}",
        "owner_email": email,
        "contact_email": email,
        "password_hash": "",
        "description": "",
        "tags": [],
        "active": True,
        "visibility": "private",
        "created_at": now,
        "updated_at": now,
    }
    await register_rows(w.ch, [row])


def _person(org: str, person: str, *, issued_at: int | None = None) -> str:
    from server.auth.jwt import mint_token

    return mint_token(
        subject=person,
        org=org,
        namespaces=["*"],
        roles=["writer"],
        ttl_seconds=600,
        is_service_account=False,
        issued_at=issued_at,
    )


async def _authenticated(w: World, token: str) -> bool:
    r = await w.client.get("/v1/whoami", headers={"Authorization": f"Bearer {token}"})
    assert r.status_code == 200, r.text[:300]
    return bool(r.json()["authenticated"])


async def _pushed(w: World, event: str) -> None:
    from server.auth import revocation, security_events

    r: httpx.Response = await w.client.post(
        security_events.PATH, content=event, headers={"Content-Type": security_events.CONTENT_TYPE}
    )
    assert r.status_code == 202, r.text[:300]
    await revocation.refresh()  # what every replica does within its revocation interval


@pytest.fixture
def transmitter(world: World, monkeypatch: pytest.MonkeyPatch) -> EventTransmitter:
    """The transmitter of the world's org alone."""
    return fake_event_transmitter(monkeypatch, audience=AUDIENCE, orgs=[world.org])


@pytest.fixture
def stopped(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """The subjects whose connected accounts a revocation stopped: the served app is not
    started, so it binds no lifecycle of its own."""
    from server.auth import account_lifecycle

    subjects: list[str] = []

    async def stop(named: list[str], **_: Any) -> None:
        subjects.extend(named)

    monkeypatch.setattr(account_lifecycle, "_stopper", stop)
    return subjects


async def test_a_session_revoked_event_ends_the_persons_earlier_tokens_and_sessions(
    world: World, transmitter: EventTransmitter, stopped: list[str]
) -> None:
    from server.auth import oauth

    w = world
    await _signed_in_with_sso(w, w.org, w.ada)
    now = int(time.time())
    earlier, others = (
        _person(w.org, w.ada, issued_at=now - 60),
        _person(w.org, w.bob, issued_at=now - 60),
    )
    assert await _authenticated(w, earlier) and await _authenticated(w, others)

    await _pushed(w, transmitter.session_revoked(w.ada, now - 30))
    assert not await _authenticated(w, earlier) and stopped == [w.ada]
    # The sign-in session that began before the event refreshes no more: the refresh grant
    # mints through `issue_tokens`, which reads the person's revocations from the store.
    session: Any = {
        "client_id": "loom-cli",
        "redirect_uri": "",
        "code_challenge": "",
        "subject": w.ada,
        "org": w.org,
        "namespaces": ["*"],
        "roles": ["writer"],
        "exp": now + 600,
        "family": uuid.uuid4().hex,
        "upstream_refresh": "",
    }
    with pytest.raises(oauth.OAuthError) as refused:
        await oauth.issue_tokens(session, "loom-cli", since=now - 60)
    assert refused.value.error == "invalid_grant"
    # A token issued after the event, and another person's, still serve.
    assert await _authenticated(w, _person(w.org, w.ada))
    assert await _authenticated(w, others)


async def test_an_event_for_a_person_no_listed_org_holds_revokes_nothing(
    world: World, transmitter: EventTransmitter, stopped: list[str]
) -> None:
    """The transmitter lists the world's org: a person signed in to another org only is not
    its to name, and another org's person of the same name at another domain is untouched
    by the event for the world's."""
    from server.auth import revocation

    w = world
    elsewhere = unique_org("events-other")
    outsider = f"carol@{uuid.uuid4().hex[:8]}.example.com"
    namesake = f"ada@{uuid.uuid4().hex[:8]}.example.net"
    for person in (outsider, namesake):
        await _signed_in_with_sso(w, elsewhere, person)
    await _signed_in_with_sso(w, w.org, w.ada)
    now = int(time.time())

    await _pushed(w, transmitter.session_revoked(outsider, now - 30))
    assert stopped == []
    await _pushed(w, transmitter.session_revoked(w.ada, now - 30))
    # Read from the store, as every mint and refresh reads it.
    assert not await revocation.subjects_revoked(
        [outsider, namesake], issued_at=now - 60, org=elsewhere
    )
    assert await revocation.subjects_revoked([w.ada], issued_at=now - 60, org=w.org)

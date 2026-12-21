"""A session-revoked security event on the stores a server uses, through the real route in
this process: an event a configured transmitter signed for a person's email revokes the
tokens issued to that person before the event, on the revocation list every replica loads.
A token issued after it, and another person's, still serve."""

from __future__ import annotations

import json
import time
import uuid
from typing import Any

import httpx
import jwt as pyjwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa

from tests.integration.test_delegation_consent import World
from tests.integration.test_delegation_consent import world as world  # the fixture
from tests.integration.test_sender_constrained import served as served  # the fixture

pytestmark = pytest.mark.asyncio

TRANSMITTER = "https://idp.example.com"
AUDIENCE = "https://loom.example.com/v1/auth/security-events"
KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)


def _person(w: World, person: str, *, issued_at: int | None = None) -> str:
    from server.auth.jwt import mint_token

    return mint_token(
        subject=person,
        org=w.org,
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


def _event(email: str, at: int) -> str:
    from server.auth import security_events

    claims = {
        "iss": TRANSMITTER,
        "aud": AUDIENCE,
        "iat": int(time.time()),
        "jti": uuid.uuid4().hex,
        "events": {
            security_events.SESSION_REVOKED: {
                "subject": {"format": "email", "email": email},
                "event_timestamp": at,
            }
        },
    }
    headers = {"typ": "secevent+jwt", "kid": "t-1"}
    return pyjwt.encode(claims, KEY, algorithm="RS256", headers=headers)


async def test_a_session_revoked_event_ends_the_persons_earlier_tokens(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.auth import issuer_keys, revocation, security_events
    from server.settings import settings

    w = world
    spec = {"jwks_url": f"{TRANSMITTER}/keys", "audience": AUDIENCE, "orgs": [w.org]}
    monkeypatch.setattr(
        settings, "auth_security_event_transmitters_json", json.dumps({TRANSMITTER: spec})
    )

    async def key_for(url: str, kid: str, **kw: Any) -> issuer_keys.Key | None:
        return (
            issuer_keys.Key(KEY.public_key()) if (url, kid) == (spec["jwks_url"], "t-1") else None
        )

    monkeypatch.setattr(issuer_keys, "key_for", key_for)
    now = int(time.time())
    earlier, others = _person(w, w.ada, issued_at=now - 60), _person(w, w.bob, issued_at=now - 60)
    assert await _authenticated(w, earlier) and await _authenticated(w, others)

    r: httpx.Response = await w.client.post(
        security_events.PATH,
        content=_event(w.ada, now - 30),
        headers={"Content-Type": security_events.CONTENT_TYPE},
    )
    assert r.status_code == 202, r.text[:300]
    await revocation.refresh()
    assert not await _authenticated(w, earlier)
    # A token issued after the event, and another person's, still serve.
    assert await _authenticated(w, _person(w, w.ada))
    assert await _authenticated(w, others)

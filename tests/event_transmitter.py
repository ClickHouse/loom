"""A fake security event transmitter (RFC 8417 events, pushed as RFC 8935 says) for the
receiver at `POST /v1/auth/security-events`: the RSA key that signs its events, and the
setting that names it.

`fake_event_transmitter(monkeypatch, audience=..., orgs=...)` configures the receiver for a
new transmitter and serves its key through a stubbed `issuer_keys.key_for`;
`EventTransmitter.event` and `.session_revoked` sign the events it pushes.
"""

from __future__ import annotations

import json
import time
import uuid
from collections.abc import Sequence
from typing import Any

import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa

from server.auth import issuer_keys
from server.auth.security_events import SESSION_REVOKED
from server.settings import settings

ISSUER = "https://idp.example.com"
KID = "t-1"


class EventTransmitter:
    """A transmitter: its issuer, the URL it publishes its key at, the audience its events
    name the receiver by, and the RSA key that signs them under KID."""

    def __init__(self, audience: str, issuer: str = ISSUER) -> None:
        self.issuer, self.audience = issuer, audience
        self.jwks_url = f"{issuer}/keys"
        self.key = rsa.generate_private_key(public_exponent=65537, key_size=2048)

    def setting(self, orgs: Sequence[str]) -> str:
        """`auth_security_event_transmitters_json` naming this transmitter for `orgs`."""
        spec = {"jwks_url": self.jwks_url, "audience": self.audience, "orgs": list(orgs)}
        return json.dumps({self.issuer: spec})

    async def key_for(self, url: str, kid: str, **_: Any) -> issuer_keys.Key | None:
        """`issuer_keys.key_for` as this transmitter's keys URL answers it."""
        if (url, kid) != (self.jwks_url, KID):
            return None
        return issuer_keys.Key(self.key.public_key())

    def event(
        self,
        events: dict[str, Any],
        *,
        key: Any = None,
        alg: str = "RS256",
        header: dict[str, Any] | None = None,
        **claims: Any,
    ) -> str:
        """A signed event token carrying `events`, issued now; `claims` add to or replace
        its own, `header` its header's, and `key` and `alg` sign it instead."""
        body = {
            "iss": self.issuer,
            "aud": self.audience,
            "iat": int(time.time()),
            "jti": uuid.uuid4().hex,
            "events": events,
            **claims,
        }
        head = {"typ": "secevent+jwt", "kid": KID, **(header or {})}
        return jwt.encode(body, key or self.key, algorithm=alg, headers=head)

    def session_revoked(self, email: str, at: float | None = None, **claims: Any) -> str:
        """A session-revoked event for `email`, at `at` (unix seconds) when given."""
        event: dict[str, Any] = {"subject": {"format": "email", "email": email}}
        if at is not None:
            event["event_timestamp"] = at
        return self.event({SESSION_REVOKED: event}, **claims)


def fake_event_transmitter(
    monkeypatch: pytest.MonkeyPatch, *, audience: str, orgs: Sequence[str]
) -> EventTransmitter:
    """A new transmitter the receiver is configured for, reaching `orgs`, its key served
    through a stubbed `issuer_keys.key_for`."""
    t = EventTransmitter(audience)
    monkeypatch.setattr(settings, "auth_security_event_transmitters_json", t.setting(orgs))
    monkeypatch.setattr(issuer_keys, "key_for", t.key_for)
    return t

"""The receiver of security events an identity provider pushes (RFC 8417 security event
tokens, push delivery RFC 8935): `POST /v1/auth/security-events`.

`auth_security_event_transmitters_json` names each transmitter by its issuer, with the URL
of its keys, the audience its events name this receiver by, and the orgs whose directories
may map an event's subject to people. An event is verified (`verify_set`) against that
transmitter alone: an asymmetric signature by one of its keys, its audience, an `iat` no
older than `MAX_AGE_S`, a `jti`, and exactly one event. A session-revoked event (OpenID
CAEP) whose subject is an email revokes, in each listed org this cell holds, every token
issued to the people the org's directory pairs with that email before the event
(`subject_revocation.revoke_in_org` with a cutoff): sessions end, and a later sign-in
works. Every replica reloads revocations within `jwt_revocation_cache_ttl_seconds`. Other
event types and subject formats are accepted and ignored.

A replayed event computes the same cutoff, which the stored one already covers, so a replay
changes nothing; a stale event revokes only what was issued before it. The receiver acts on
no caller's org and reads no bearer. It logs no subject and no event: it counts outcomes in
`loom.auth.security_events`. An unset setting answers 404; keys or stores that cannot be
read answer 503 with `Retry-After`, which a transmitter retries.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Final

import jwt
from fastapi import APIRouter, Request, Response
from fastapi.responses import JSONResponse

from server.auth import issuer_keys, subject_revocation, tenancy
from server.core.ch import set_query_tag
from server.core.errors import BackendUnavailableError
from server.core.principals import revocation_refusal
from server.observability import metrics
from server.settings import Transmitter, settings

log = logging.getLogger(__name__)

PATH: Final = "/v1/auth/security-events"
CONTENT_TYPE: Final = "application/secevent+jwt"
SESSION_REVOKED: Final = "https://schemas.openid.net/secevent/caep/event-type/session-revoked"
MAX_SET_BYTES: Final = 65536  # not a setting: an event is a few hundred bytes
# The oldest event accepted: a transmitter retries for hours, not days.
MAX_AGE_S: Final = 86400  # not a setting: the replay bound of a stolen event
_ALGORITHMS: Final = frozenset({"RS256", "PS256", "ES256", "EdDSA"})
_MAX_EMAIL: Final = 320


class SetRefused(Exception):
    """An event the receiver refuses, with its RFC 8935 error code (`err`)."""

    def __init__(self, err: str, description: str) -> None:
        super().__init__(description)
        self.err, self.description = err, description


@dataclass(frozen=True)
class SessionRevoked:
    """A verified session-revoked event: the email it names and the revocation cutoff."""

    email: str
    at: datetime


async def verify_set(
    raw: bytes, transmitters: Mapping[str, Transmitter]
) -> tuple[str, dict[str, Any]]:
    """The issuer and claims of a security event token one of `transmitters` signed;
    SetRefused otherwise. KeysUnavailable when the issuer's keys cannot be fetched."""
    try:
        token = raw.decode("ascii").strip()
        header = jwt.get_unverified_header(token)
        unverified = jwt.decode(token, options={"verify_signature": False})
    except (UnicodeDecodeError, jwt.PyJWTError):
        raise SetRefused("invalid_request", "the body is not a signed JWT") from None
    typ = str(header.get("typ") or "").lower().removeprefix("application/")
    if typ != "secevent+jwt":
        raise SetRefused("invalid_request", "the token's typ is not secevent+jwt")
    alg = header.get("alg")
    if alg not in _ALGORITHMS:
        raise SetRefused("invalid_request", f"the token's alg is not one of {sorted(_ALGORITHMS)}")
    issuer = unverified.get("iss")
    if not isinstance(issuer, str) or issuer not in transmitters:
        raise SetRefused("invalid_issuer", "the issuer is not a configured transmitter")
    t = transmitters[issuer]
    kid = header.get("kid")
    held = await issuer_keys.key_for(t.jwks_url, kid if isinstance(kid, str) else "", sign_in=False)
    if held is None or held.federated:
        raise SetRefused("invalid_key", "no key of the transmitter has the token's kid")
    try:
        claims: dict[str, Any] = jwt.decode(
            token,
            held.key,
            algorithms=[alg],
            audience=t.audience,
            issuer=issuer,
            options={"require": ["iss", "aud", "iat", "jti", "events"], "verify_exp": True},
            leeway=settings.jwt_leeway_seconds,
        )
    except jwt.InvalidAudienceError:
        raise SetRefused("invalid_audience", "the token is for another audience") from None
    except (jwt.InvalidSignatureError, jwt.InvalidKeyError, TypeError, ValueError):
        raise SetRefused("invalid_key", "the signature does not verify") from None
    except jwt.PyJWTError as e:
        raise SetRefused("invalid_request", f"the token is refused: {e}") from None
    _check_claims(claims)
    return issuer, claims


def _check_claims(claims: Mapping[str, Any]) -> None:
    iat, jti, events = claims["iat"], claims["jti"], claims["events"]
    if isinstance(iat, bool) or not isinstance(iat, int | float):
        raise SetRefused("invalid_request", "iat is not a number")
    if iat < time.time() - MAX_AGE_S - settings.jwt_leeway_seconds:
        raise SetRefused("invalid_request", f"the event is older than {MAX_AGE_S} seconds")
    if not isinstance(jti, str) or not 0 < len(jti) <= 256:
        raise SetRefused("invalid_request", "jti is not 1 to 256 characters")
    if not isinstance(events, dict) or len(events) != 1:
        raise SetRefused("invalid_request", "the token carries exactly one event")


def session_revoked(claims: Mapping[str, Any]) -> SessionRevoked | None:
    """The session-revoked event `claims` carry, when its subject is an email (the format
    `email`, or `complex` with an email `user`); None for any other event or subject.
    SetRefused for an `event_timestamp` that is not a number."""
    event = claims["events"].get(SESSION_REVOKED)
    if not isinstance(event, dict):
        return None
    email = _email_of(claims.get("sub_id") or event.get("subject"))
    if email is None or revocation_refusal(email):
        return None
    ts = event.get("event_timestamp", claims["iat"])
    if isinstance(ts, bool) or not isinstance(ts, int | float):
        raise SetRefused("invalid_request", "event_timestamp is not a number")
    return SessionRevoked(email, subject_revocation.cutoff(datetime.fromtimestamp(ts, UTC)))


def _email_of(subject: object) -> str | None:
    """The email a subject identifier (RFC 9493) names, directly or as a complex subject's
    `user`; None for any other format."""
    if isinstance(subject, dict) and subject.get("format") == "complex":
        subject = subject.get("user")
    if not isinstance(subject, dict) or subject.get("format") != "email":
        return None
    email = subject.get("email")
    if not isinstance(email, str):
        return None
    email = email.strip()
    if not 0 < len(email) <= _MAX_EMAIL or "@" not in email or not email.isprintable():
        return None
    return email


async def apply(issuer: str, claims: Mapping[str, Any], t: Transmitter) -> str:
    """What a verified event does, as its outcome: `applied` when a session-revoked event
    revoked its person's earlier tokens in at least one of `t.orgs` this cell holds,
    `ignored` otherwise. Raises BackendUnavailableError when whether an org is held, its
    directory or the revocations cannot be read or written, revoking what it could."""
    event = session_revoked(claims)
    if event is None:
        return "ignored"
    reason = f"session revoked at the identity provider ({issuer})"
    applied = False
    for org in t.orgs:
        if not await tenancy.is_held(org, unread_raises=True):
            continue  # another cell's org
        await subject_revocation.revoke_in_org(
            org, event.email, by=f"security-event:{issuer}", reason=reason, at=event.at
        )
        applied = True
    return "applied" if applied else "ignored"


# ---- the route -------------------------------------------------------------------------------

router = APIRouter()


def _refusal(status: int, err: str, description: str) -> JSONResponse:
    """RFC 8935's error answer."""
    return JSONResponse({"err": err, "description": description}, status_code=status)


@router.post(PATH)
async def receive(request: Request) -> Response:
    set_query_tag("auth.security_event")  # this route is not under the transports
    transmitters = settings.security_event_transmitters()
    if not transmitters:
        return Response(status_code=404)
    if request.headers.get("content-type", "").split(";")[0].strip().lower() != CONTENT_TYPE:
        metrics.record_security_event("unverifiable")
        return _refusal(400, "invalid_request", f"send the event as {CONTENT_TYPE}")
    raw = bytearray()
    async for chunk in request.stream():
        if len(raw) + len(chunk) > MAX_SET_BYTES:
            metrics.record_security_event("unverifiable")
            return Response(status_code=413)
        raw.extend(chunk)
    try:
        issuer, claims = await verify_set(bytes(raw), transmitters)
        outcome = await apply(issuer, claims, transmitters[issuer])
    except SetRefused as e:
        metrics.record_security_event("unverifiable")
        log.info("security event refused: %s", e.err)  # never the subject or the token
        return _refusal(400, e.err, e.description)
    except (issuer_keys.KeysUnavailable, BackendUnavailableError) as e:
        metrics.record_security_event("unavailable")
        log.warning("security event not applied, the transmitter retries: %s", type(e).__name__)
        return Response(status_code=503, headers={"Retry-After": "30"})
    metrics.record_security_event(outcome)
    return Response(status_code=202)


def attach(app: Any) -> None:
    app.include_router(router)

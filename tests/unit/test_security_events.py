"""POST /v1/auth/security-events: a session-revoked event a configured transmitter signed
revokes, in each listed org this cell holds, the person's tokens issued before the event;
any other event is accepted and ignored, and one that does not verify is refused with its
RFC 8935 error code, the subject never logged."""

from __future__ import annotations

import json
import logging
import time
from datetime import UTC, datetime
from typing import Any

import jwt as pyjwt
import pytest
from cryptography.hazmat.primitives.asymmetric import ec, rsa
from fastapi import FastAPI
from fastapi.testclient import TestClient

from server.auth import issuer_keys, security_events, subject_revocation, tenancy
from server.core.errors import BackendUnavailableError
from server.observability import metrics
from server.settings import settings

ISSUER = "https://idp.example.com"
AUDIENCE = "https://loom.example/v1/auth/security-events"
KEYS = "https://idp.example.com/keys"
EMAIL = "ada@example.com"
KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)
OTHER_KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)


class World:
    """What the receiver read and wrote, and what it counted."""

    def __init__(self) -> None:
        self.held = {"acme"}
        self.unread_tenancy = False
        self.store_down = False
        self.keys_down = False
        self.revoked: list[tuple[str, str, str, datetime | None]] = []
        self.outcomes: list[str] = []


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> World:
    w = World()
    spec = {"jwks_url": KEYS, "audience": AUDIENCE, "orgs": ["acme", "globex"]}
    monkeypatch.setattr(
        settings, "auth_security_event_transmitters_json", json.dumps({ISSUER: spec})
    )

    async def key_for(url: str, kid: str, **kw: Any) -> issuer_keys.Key | None:
        assert url == KEYS and kw == {"sign_in": False}
        if w.keys_down:
            raise issuer_keys.KeysUnavailable("down")
        return issuer_keys.Key(KEY.public_key()) if kid == "t-1" else None

    async def is_held(org: str, *, unread_raises: bool = False) -> bool:
        assert unread_raises
        if w.unread_tenancy:
            raise BackendUnavailableError("unread", operation="tenancy")
        return org in w.held

    async def revoke_in_org(
        org: str, subject: str, *, by: str, reason: str = "", at: datetime | None = None
    ) -> list[Any]:
        if w.store_down:
            raise BackendUnavailableError("down", operation="revocation")
        w.revoked.append((org, subject, by, at))
        return []

    monkeypatch.setattr(issuer_keys, "key_for", key_for)
    monkeypatch.setattr(tenancy, "is_held", is_held)
    monkeypatch.setattr(subject_revocation, "revoke_in_org", revoke_in_org)
    monkeypatch.setattr(metrics, "record_security_event", w.outcomes.append)
    return w


def _event(
    *,
    key: Any = KEY,
    alg: str = "RS256",
    header: dict[str, Any] | None = None,
    event: dict[str, Any] | None = None,
    events: dict[str, Any] | None = None,
    **claims: Any,
) -> str:
    now = int(time.time())
    revoked = {"subject": {"format": "email", "email": EMAIL}, "event_timestamp": now - 30}
    body: dict[str, Any] = {
        "iss": ISSUER,
        "aud": AUDIENCE,
        "iat": now,
        "jti": "e-1",
        "events": events
        if events is not None
        else {security_events.SESSION_REVOKED: event or revoked},
        **claims,
    }
    head = {"typ": "secevent+jwt", "kid": "t-1", **(header or {})}
    return pyjwt.encode(body, key, algorithm=alg, headers=head)


def _push(token: str | bytes, content_type: str = security_events.CONTENT_TYPE) -> Any:
    app = FastAPI()
    security_events.attach(app)
    return TestClient(app).post(
        security_events.PATH, content=token, headers={"Content-Type": content_type}
    )


def test_a_session_revoked_event_revokes_the_persons_earlier_tokens_in_each_held_org(
    world: World,
) -> None:
    now = int(time.time())
    r = _push(
        _event(event={"subject": {"format": "email", "email": EMAIL}, "event_timestamp": now - 30})
    )
    assert (r.status_code, r.content) == (202, b"")
    # globex is listed but held by another cell: that cell applies the event it receives.
    [(org, subject, by, at)] = world.revoked
    assert (org, subject, by) == ("acme", EMAIL, f"security-event:{ISSUER}")
    assert at == subject_revocation.cutoff(datetime.fromtimestamp(now - 30, UTC))
    assert world.outcomes == ["applied"]


def test_every_held_listed_org_is_revoked_in(world: World) -> None:
    world.held = {"acme", "globex"}
    assert _push(_event()).status_code == 202
    assert [r[0] for r in world.revoked] == ["acme", "globex"]


def test_an_event_without_its_timestamp_cuts_off_at_its_issue_time(world: World) -> None:
    iat = int(time.time()) - 60
    event = {"subject": {"format": "email", "email": EMAIL}}
    assert _push(_event(event=event, iat=iat)).status_code == 202
    assert world.revoked[0][3] == subject_revocation.cutoff(datetime.fromtimestamp(iat, UTC))


@pytest.mark.parametrize(
    "where",
    [
        {"sub_id": {"format": "email", "email": EMAIL}},
        {"sub_id": {"format": "complex", "user": {"format": "email", "email": EMAIL}}},
        {"event": {"subject": {"format": "complex", "user": {"format": "email", "email": EMAIL}}}},
    ],
    ids=["sub_id", "complex sub_id", "complex event subject"],
)
def test_an_email_named_by_sub_id_or_a_complex_subject_is_revoked(
    world: World, where: dict[str, Any]
) -> None:
    claims = dict(where)
    event = claims.pop("event", {"event_timestamp": int(time.time())})
    assert _push(_event(event=event, **claims)).status_code == 202
    assert [r[1] for r in world.revoked] == [EMAIL]


@pytest.mark.parametrize(
    "events",
    [
        {"https://schemas.openid.net/secevent/caep/event-type/credential-change": {}},
        {security_events.SESSION_REVOKED: {"subject": {"format": "opaque", "id": "x-1"}}},
        {security_events.SESSION_REVOKED: {"subject": {"format": "email", "email": "no-at-sign"}}},
        {
            security_events.SESSION_REVOKED: {
                "subject": {"format": "iss_sub", "iss": ISSUER, "sub": "s"}
            }
        },
    ],
    ids=["another event type", "opaque subject", "not an email", "issuer and subject"],
)
def test_another_event_or_subject_format_is_accepted_and_ignored(
    world: World, events: dict[str, Any]
) -> None:
    assert _push(_event(events=events)).status_code == 202
    assert world.revoked == [] and world.outcomes == ["ignored"]


def test_an_event_for_orgs_no_cell_here_holds_is_ignored(world: World) -> None:
    world.held = set()
    assert _push(_event()).status_code == 202
    assert world.revoked == [] and world.outcomes == ["ignored"]


def test_a_replayed_event_revokes_with_the_same_cutoff(world: World) -> None:
    token = _event()
    assert _push(token).status_code == _push(token).status_code == 202
    first, again = world.revoked
    assert first == again


def _refused(r: Any, err: str) -> None:
    assert r.status_code == 400, r.text
    assert r.json()["err"] == err


@pytest.mark.parametrize(
    ("token", "err"),
    [
        (lambda: _event(iss="https://other.example.com"), "invalid_issuer"),
        (lambda: _event(aud="https://elsewhere.example"), "invalid_audience"),
        (lambda: _event(key=OTHER_KEY), "invalid_key"),
        (lambda: _event(header={"kid": "t-2"}), "invalid_key"),
        (lambda: _event(header={"typ": "JWT"}), "invalid_request"),
        (
            lambda: pyjwt.encode(
                {"iss": ISSUER}, "s" * 32, algorithm="HS256", headers={"typ": "secevent+jwt"}
            ),
            "invalid_request",
        ),
        (
            lambda: _event(iat=int(time.time()) - security_events.MAX_AGE_S - 3600),
            "invalid_request",
        ),
        (lambda: _event(jti=""), "invalid_request"),
        (lambda: _event(events={}), "invalid_request"),
        (
            lambda: _event(events={security_events.SESSION_REVOKED: {}, "urn:example:other": {}}),
            "invalid_request",
        ),
        (
            lambda: _event(
                event={"subject": {"format": "email", "email": EMAIL}, "event_timestamp": "soon"}
            ),
            "invalid_request",
        ),
        (lambda: "not a token", "invalid_request"),
    ],
    ids=[
        "unknown issuer",
        "another audience",
        "another key",
        "unknown kid",
        "typ",
        "shared secret",
        "too old",
        "empty jti",
        "no event",
        "two events",
        "timestamp not a number",
        "not a JWT",
    ],
)
def test_an_event_that_does_not_verify_is_refused_with_its_code(
    world: World, token: Any, err: str
) -> None:
    _refused(_push(token()), err)
    assert world.revoked == [] and world.outcomes == ["unverifiable"]


def test_an_event_missing_a_required_claim_is_refused(world: World) -> None:
    now = int(time.time())
    for missing in ("iat", "jti", "events"):
        body = {"iss": ISSUER, "aud": AUDIENCE, "iat": now, "jti": "e-1", "events": {"urn:x": {}}}
        del body[missing]
        token = pyjwt.encode(
            body, KEY, algorithm="RS256", headers={"typ": "secevent+jwt", "kid": "t-1"}
        )
        _refused(_push(token), "invalid_request")
    assert world.revoked == []


def test_an_ec_signed_event_with_the_full_media_type_verifies(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    ec_key = ec.generate_private_key(ec.SECP256R1())

    async def key_for(url: str, kid: str, **kw: Any) -> issuer_keys.Key:
        return issuer_keys.Key(ec_key.public_key())

    monkeypatch.setattr(issuer_keys, "key_for", key_for)
    token = _event(key=ec_key, alg="ES256", header={"typ": "application/secevent+jwt"})
    assert _push(token, f"{security_events.CONTENT_TYPE}; charset=utf-8").status_code == 202


def test_another_content_type_is_refused(world: World) -> None:
    _refused(_push(_event(), "application/jwt"), "invalid_request")
    assert world.outcomes == ["unverifiable"]


def test_a_body_past_the_bound_is_refused_unread(world: World) -> None:
    r = _push(b"x" * (security_events.MAX_SET_BYTES + 1))
    assert r.status_code == 413 and world.outcomes == ["unverifiable"]


@pytest.mark.parametrize("down", ["keys_down", "unread_tenancy", "store_down"])
def test_keys_or_stores_that_cannot_be_read_answer_a_retryable_503(world: World, down: str) -> None:
    setattr(world, down, True)
    r = _push(_event())
    assert (r.status_code, r.headers["Retry-After"]) == (503, "30")
    assert world.outcomes == ["unavailable"]


def test_unset_the_receiver_is_not_there(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "auth_security_event_transmitters_json", "")
    assert _push(_event()).status_code == 404
    assert world.outcomes == []


def test_neither_the_subject_nor_the_token_is_logged(
    world: World, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    refused = _event(aud="https://elsewhere.example")
    _push(refused)
    _push(_event())
    world.keys_down = True
    _push(_event())
    assert caplog.records, "the refusal and the 503 are logged"
    assert EMAIL not in caplog.text and refused not in caplog.text


def test_an_outcome_is_counted_under_its_name(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[dict[str, str]] = []

    class Counter:
        def add(self, n: int, attributes: dict[str, str]) -> None:
            calls.append(attributes)

    monkeypatch.setattr(metrics, "_security_events", Counter())
    for outcome in metrics.SECURITY_EVENT_OUTCOMES:
        metrics.record_security_event(outcome)
    assert [c["outcome"] for c in calls] == ["applied", "ignored", "unverifiable", "unavailable"]

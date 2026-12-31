"""POST /v1/auth/security-events: a session-revoked event a configured transmitter signed
revokes, in each listed org this cell holds whose directory has the person's email verified,
the person's tokens issued before the event; any other event, and an email no listed org
holds, is accepted and ignored, and one that does not verify is refused with its RFC 8935
error code, the subject never logged."""

from __future__ import annotations

import logging
import math
import time
from datetime import UTC, datetime, timedelta
from typing import Any

import jwt as pyjwt
import pytest
from cryptography.hazmat.primitives.asymmetric import ec, rsa
from fastapi import FastAPI
from fastapi.testclient import TestClient

from server.auth import (
    aliases,
    claims,
    issuer_keys,
    oauth,
    revocation,
    security_events,
    subject_revocation,
    tenancy,
)
from server.core.errors import BackendUnavailableError
from server.observability import metrics
from server.settings import settings
from tests.event_transmitter import EventTransmitter, fake_event_transmitter

AUDIENCE = "https://loom.example/v1/auth/security-events"
EMAIL = "ada@example.com"
OTHER_KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)


class World:
    """The transmitter, what the receiver read and wrote, and what it counted."""

    def __init__(self, transmitter: EventTransmitter) -> None:
        self.transmitter = transmitter
        self.held = {"acme"}
        # Each org's people, by the email an account of theirs has verified.
        self.people = {"acme": {EMAIL}, "globex": {EMAIL}}
        self.unread_tenancy = False
        self.directory_down = False
        self.store_down = False
        self.keys_down = False
        self.marks_down = False
        # The orgs where more pairs name the email than the directory read takes.
        self.over_bound: set[str] = set()
        # The orgs whose revocations cannot be written.
        self.store_down_in: set[str] = set()
        self.revoked: list[tuple[str, str, str, datetime | None]] = []
        # The sign-in state's single-use marks: key -> when it expires.
        self.marks: dict[str, int] = {}
        self.outcomes: list[str] = []


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> World:
    w = World(fake_event_transmitter(monkeypatch, audience=AUDIENCE, orgs=["acme", "globex"]))
    served = w.transmitter.key_for

    async def key_for(url: str, kid: str, **kw: Any) -> issuer_keys.Key | None:
        assert kw == {"sign_in": False}
        if w.keys_down:
            raise issuer_keys.KeysUnavailable("down")
        return await served(url, kid)

    async def is_held(org: str, *, unread_raises: bool = False) -> bool:
        assert unread_raises
        if w.unread_tenancy:
            raise BackendUnavailableError("unread", operation="tenancy")
        return org in w.held

    async def verified_tie(
        org: str, subject: str, *, with_aliases: bool = True, **_: Any
    ) -> tuple[list[str], bool]:
        assert not with_aliases
        if w.directory_down:
            raise BackendUnavailableError("unread", operation="directory")
        return [subject], subject in w.people.get(org, set())

    async def revoke_in_org(
        org: str, subject: str, *, by: str, reason: str = "", at: datetime | None = None
    ) -> list[Any]:
        if w.store_down or org in w.store_down_in:
            raise BackendUnavailableError("down", operation="revocation")
        w.revoked.append((org, subject, by, at))
        if org in w.over_bound:
            raise aliases.TooManySpellings
        return []

    def counted(*, outcome: str) -> None:
        w.outcomes.append(outcome)

    async def used(key: str) -> bool:
        if w.marks_down:
            raise claims.Busy("down")
        return key in w.marks

    async def use_once(key: str, expires_at: int) -> bool:
        if w.marks_down:
            raise claims.Busy("down")
        return w.marks.setdefault(key, expires_at) == expires_at

    monkeypatch.setattr(oauth.store, "used", used)
    monkeypatch.setattr(oauth.store, "use_once", use_once)
    monkeypatch.setattr(issuer_keys, "key_for", key_for)
    monkeypatch.setattr(tenancy, "is_held", is_held)
    monkeypatch.setattr(aliases, "verified_tie", verified_tie)
    monkeypatch.setattr(subject_revocation, "revoke_in_org", revoke_in_org)
    monkeypatch.setattr(metrics, "record_security_event", counted)
    return w


def _event(
    w: World,
    *,
    event: dict[str, Any] | None = None,
    events: dict[str, Any] | None = None,
    **kw: Any,
) -> str:
    """A session-revoked event for EMAIL 30 seconds ago, unless `event` or `events` say
    otherwise; `kw` as `EventTransmitter.event` takes them."""
    revoked = {"subject": {"format": "email", "email": EMAIL}, "event_timestamp": _now() - 30}
    if events is None:
        events = {security_events.SESSION_REVOKED: event or revoked}
    return w.transmitter.event(events, **kw)


def _now() -> int:
    return int(time.time())


def _push(token: str | bytes, content_type: str = security_events.CONTENT_TYPE) -> Any:
    app = FastAPI()
    security_events.attach(app)
    return TestClient(app).post(
        security_events.PATH, content=token, headers={"Content-Type": content_type}
    )


def test_a_session_revoked_event_revokes_the_persons_earlier_tokens_in_each_held_org(
    world: World,
) -> None:
    at = _now() - 30
    r = _push(world.transmitter.session_revoked(EMAIL, at))
    assert (r.status_code, r.content) == (202, b"")
    # globex is listed but held by another cell: that cell applies the event it receives.
    [(org, subject, by, cutoff)] = world.revoked
    assert (org, subject, by) == ("acme", EMAIL, f"security-event:{world.transmitter.issuer}")
    assert cutoff == subject_revocation.cutoff(datetime.fromtimestamp(at, UTC))
    assert world.outcomes == ["applied"]


def test_every_held_listed_org_is_revoked_in(world: World) -> None:
    world.held = {"acme", "globex"}
    assert _push(_event(world)).status_code == 202
    assert [r[0] for r in world.revoked] == ["acme", "globex"]


def test_only_a_listed_org_whose_directory_holds_the_person_is_revoked_in(world: World) -> None:
    world.held, world.people = {"acme", "globex"}, {"globex": {EMAIL}}
    assert _push(_event(world)).status_code == 202
    assert [r[0] for r in world.revoked] == ["globex"] and world.outcomes == ["applied"]


def test_an_email_no_listed_orgs_directory_holds_revokes_nothing(world: World) -> None:
    """A person of an org the transmitter does not list, or a platform operator, is not
    its to name: the revocation would hold in every org."""
    world.held = {"acme", "globex", "initech"}
    world.people["initech"] = {"bob@initech.example"}
    assert _push(world.transmitter.session_revoked("bob@initech.example")).status_code == 202
    assert world.revoked == [] and world.outcomes == ["ignored"]


def test_an_event_without_its_timestamp_cuts_off_at_its_issue_time(world: World) -> None:
    iat = _now() - 60
    assert _push(world.transmitter.session_revoked(EMAIL, iat=iat)).status_code == 202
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
    event = claims.pop("event", {"event_timestamp": _now()})
    assert _push(_event(world, event=event, **claims)).status_code == 202
    assert [r[1] for r in world.revoked] == [EMAIL]


@pytest.mark.parametrize(
    "events",
    [
        {"https://schemas.openid.net/secevent/caep/event-type/credential-change": {}},
        {security_events.SESSION_REVOKED: {"subject": {"format": "opaque", "id": "x-1"}}},
        {security_events.SESSION_REVOKED: {"subject": {"format": "email", "email": "no-at-sign"}}},
        {
            security_events.SESSION_REVOKED: {
                "subject": {"format": "iss_sub", "iss": "https://idp.example.com", "sub": "s"}
            }
        },
    ],
    ids=["another event type", "opaque subject", "not an email", "issuer and subject"],
)
def test_another_event_or_subject_format_is_accepted_and_ignored(
    world: World, events: dict[str, Any]
) -> None:
    assert _push(_event(world, events=events)).status_code == 202
    assert world.revoked == [] and world.outcomes == ["ignored"]


def test_an_event_for_orgs_no_cell_here_holds_is_ignored(world: World) -> None:
    world.held = set()
    assert _push(_event(world)).status_code == 202
    assert world.revoked == [] and world.outcomes == ["ignored"]


def test_a_replayed_event_is_ignored_while_it_verifies(world: World) -> None:
    iat = _now() - 60
    token = world.transmitter.session_revoked(EMAIL, iat - 30, iat=iat)
    assert _push(token).status_code == _push(token).status_code == 202
    assert len(world.revoked) == 1 and world.outcomes == ["applied", "ignored"]
    # Remembered until the event no longer verifies, and by issuer and jti alone.
    [until] = world.marks.values()
    assert until == iat + security_events.MAX_AGE_S + settings.jwt_leeway_seconds + 1
    assert _push(world.transmitter.session_revoked(EMAIL, iat - 30, iat=iat)).status_code == 202
    assert len(world.revoked) == 2


def test_a_replay_of_an_ignored_event_reads_no_directory(world: World) -> None:
    token = world.transmitter.session_revoked("bob@initech.example")
    _push(token)
    world.directory_down = True
    assert _push(token).status_code == 202 and world.outcomes == ["ignored", "ignored"]


def test_a_redelivery_of_an_event_stamped_ahead_ends_nothing_past_its_own_time(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An event stamped as late as its `iat` allows is cut off at now when it lands. Its
    mark not written, the transmitter delivers it again later, and the cutoff moves no
    further than the event's own time."""
    ahead = _now() + settings.jwt_leeway_seconds
    token = world.transmitter.session_revoked(EMAIL, ahead)
    real_use_once = oauth.store.use_once

    async def mark_lost(key: str, expires_at: int) -> bool:
        raise claims.Busy("down")

    monkeypatch.setattr(oauth.store, "use_once", mark_lost)
    assert _push(token).status_code == 503
    monkeypatch.setattr(oauth.store, "use_once", real_use_once)
    an_hour_on = revocation.from_now_on() + timedelta(hours=1)
    monkeypatch.setattr(revocation, "from_now_on", lambda: an_hour_on)
    assert _push(token).status_code == 202
    first, redelivered = (r[3] for r in world.revoked)
    own_time = revocation.past_every_token_before(datetime.fromtimestamp(ahead, UTC))
    assert first is not None and first <= redelivered == own_time < an_hour_on
    assert world.outcomes == ["unavailable", "applied"]


def _refused(r: Any, err: str) -> None:
    assert r.status_code == 400, r.text
    assert r.json()["err"] == err


def _stamped(w: World, at: Any) -> str:
    return _event(w, event={"subject": {"format": "email", "email": EMAIL}, "event_timestamp": at})


@pytest.mark.parametrize(
    ("token", "err"),
    [
        (lambda w: _event(w, iss="https://other.example.com"), "invalid_issuer"),
        (lambda w: _event(w, aud="https://elsewhere.example"), "invalid_audience"),
        (lambda w: _event(w, key=OTHER_KEY), "invalid_key"),
        (lambda w: _event(w, header={"kid": "t-2"}), "invalid_key"),
        (lambda w: _event(w, header={"typ": "JWT"}), "invalid_request"),
        (
            lambda w: pyjwt.encode(
                {"iss": w.transmitter.issuer},
                "s" * 32,
                algorithm="HS256",
                headers={"typ": "secevent+jwt"},
            ),
            "invalid_request",
        ),
        (
            lambda w: _event(w, iat=_now() - security_events.MAX_AGE_S - 3600),
            "invalid_request",
        ),
        (lambda w: _event(w, jti=""), "invalid_request"),
        (lambda w: _event(w, events={}), "invalid_request"),
        (
            lambda w: _event(
                w, events={security_events.SESSION_REVOKED: {}, "urn:example:other": {}}
            ),
            "invalid_request",
        ),
        (lambda w: _stamped(w, "soon"), "invalid_request"),
        (lambda w: _stamped(w, _now() + settings.jwt_leeway_seconds + 2), "invalid_request"),
        (lambda w: _stamped(w, math.nan), "invalid_request"),
        (lambda w: _stamped(w, -1e20), "invalid_request"),
        (lambda w: "not a token", "invalid_request"),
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
        "timestamp after iat",
        "timestamp NaN",
        "timestamp out of range",
        "not a JWT",
    ],
)
def test_an_event_that_does_not_verify_is_refused_with_its_code(
    world: World, token: Any, err: str
) -> None:
    _refused(_push(token(world)), err)
    assert world.revoked == [] and world.outcomes == ["unverifiable"]


def test_an_event_missing_a_required_claim_is_refused(world: World) -> None:
    t = world.transmitter
    for missing in ("iat", "jti", "events"):
        body = {"iss": t.issuer, "aud": AUDIENCE, "iat": _now(), "jti": "e-1", "events": {}}
        del body[missing]
        token = pyjwt.encode(
            body, t.key, algorithm="RS256", headers={"typ": "secevent+jwt", "kid": "t-1"}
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
    token = _event(world, key=ec_key, alg="ES256", header={"typ": "application/secevent+jwt"})
    assert _push(token, f"{security_events.CONTENT_TYPE}; charset=utf-8").status_code == 202


def test_another_content_type_is_refused(world: World) -> None:
    _refused(_push(_event(world), "application/jwt"), "invalid_request")
    assert world.outcomes == ["unverifiable"]


def test_a_body_past_the_bound_is_refused_unread(world: World) -> None:
    r = _push(b"x" * (security_events.MAX_SET_BYTES + 1))
    assert r.status_code == 413 and world.outcomes == ["unverifiable"]


@pytest.mark.parametrize(
    "down", ["keys_down", "unread_tenancy", "directory_down", "store_down", "marks_down"]
)
def test_keys_or_stores_that_cannot_be_read_answer_a_retryable_503(world: World, down: str) -> None:
    setattr(world, down, True)
    r = _push(_event(world))
    assert (r.status_code, r.headers["Retry-After"]) == (503, "30")
    assert world.outcomes == ["unavailable"] and world.marks == {}


def test_an_email_past_the_directory_reads_bound_is_revoked_in_every_org_and_retried(
    world: World,
) -> None:
    world.held = {"acme", "globex"}
    world.over_bound = {"acme"}
    r = _push(_event(world))
    # An hour, not an outage's half minute: each delivery repeats the revocation.
    assert (r.status_code, r.headers["Retry-After"]) == (503, "3600")
    # The org past the bound is revoked in, and the org after it still is.
    assert [org for org, *_ in world.revoked] == ["acme", "globex"]
    assert world.outcomes == ["unavailable"] and world.marks == {}


def test_a_store_that_fails_after_an_org_past_the_bound_answers_as_an_outage(
    world: World,
) -> None:
    """Fails when a listed org whose revocations cannot be written, after an org past the
    directory read's bound, is answered with the bound's retry hint or marks the event:
    the outage is the answer, and the delivery after it revokes in both orgs."""
    world.held = {"acme", "globex"}
    world.over_bound = {"acme"}
    world.store_down_in = {"globex"}
    r = _push(_event(world))
    assert (r.status_code, r.headers["Retry-After"]) == (503, "30")
    assert [org for org, *_ in world.revoked] == ["acme"]
    assert world.outcomes == ["unavailable"] and world.marks == {}


def test_unset_the_receiver_is_not_there(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "auth_security_event_transmitters_json", "")
    assert _push(_event(world)).status_code == 404
    assert world.outcomes == []


def test_neither_the_subject_nor_the_token_is_logged(
    world: World, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    refused = _event(world, aud="https://elsewhere.example")
    _push(refused)
    _push(_event(world))
    world.keys_down = True
    _push(_event(world))
    assert caplog.records, "the refusal and the 503 are logged"
    assert EMAIL not in caplog.text and refused not in caplog.text


def test_an_outcome_is_counted_under_its_name(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[dict[str, str]] = []

    class Counter:
        def add(self, n: int, attributes: dict[str, str]) -> None:
            calls.append(attributes)

    monkeypatch.setattr(metrics, "_security_events", Counter())
    for outcome in metrics.SECURITY_EVENT_OUTCOMES:
        metrics.record_security_event(outcome=outcome)
    assert [c["outcome"] for c in calls] == ["applied", "ignored", "unverifiable", "unavailable"]

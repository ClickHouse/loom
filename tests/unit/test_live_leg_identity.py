"""Whom a live leg runs as: a `connected` leg only in its owner's own session, an `obo` leg
only for a person or a bot holding their delegation, and the runner sees that answer and
a grant signer, never the caller's token."""

from __future__ import annotations

import asyncio
import dataclasses
import time
import typing
from collections.abc import Mapping
from dataclasses import dataclass
from types import SimpleNamespace
from typing import Any

import pytest

from server.auth import reach
from server.core.read_envelope import LEG_REASONS, NARROWING_REASONS, REASON_WORDS
from server.core.secrets_at_rest import seal
from server.live.app import broker, registrations
from server.live.app.reach import LiveReach
from server.live.domain import hop_grant
from server.live.domain.leg_identity import LegIdentity, ReachView, identity_for
from server.live.domain.model import LegContext, LegFailure, Registration
from server.live.store.remote_clickhouse import CREDENTIAL_PURPOSE
from tests.fixtures.live.audit import audit_rows
from tests.fixtures.live.engine import ScriptedEngine
from tests.fixtures.live.registrations import leg, operation, registration
from tests.unit.principals import principal

ORG = "acme"
OWNER = "alice"
BOT = "sa:helper"
CONSENT = "c-1"


@dataclass(frozen=True)
class Case:
    """A request's bound reach, and how a `connected` leg owned by `OWNER` and an `obo`
    leg run for it."""

    name: str
    bound: reach.Reach | None
    connected: LegIdentity
    obo: LegIdentity


def _skip(why: typing.Literal["identity", "owner"]) -> LegIdentity:
    return LegIdentity(run=False, reason=why)


def _bound(**kw: Any) -> reach.Reach:
    return reach.Reach(org=ORG, **kw)


CASES: tuple[Case, ...] = (
    Case(
        "the owner's own session",
        _bound(person=OWNER),
        LegIdentity(run=True, person=OWNER),
        LegIdentity(run=True, person=OWNER),
    ),
    Case(
        "the owner's own session for themselves as audience",
        _bound(person=OWNER, audience=reach.Audience("user", name=OWNER, sent="user:alice")),
        LegIdentity(run=True, person=OWNER, audience="user:alice"),
        LegIdentity(run=True, person=OWNER, audience="user:alice"),
    ),
    Case(
        "another person's own session",
        _bound(person="bob"),
        _skip("owner"),
        LegIdentity(run=True, person="bob"),
    ),
    Case(
        "a bot holding the owner's delegation",
        _bound(mode="delegated", person=OWNER, bot=BOT, delegation_id=CONSENT),
        _skip("owner"),
        LegIdentity(run=True, person=OWNER, bot="helper"),
    ),
    Case(
        "a delegation with no consent",
        _bound(mode="delegated", person=OWNER, bot=BOT),
        _skip("owner"),
        _skip("identity"),
    ),
    Case(
        "a trusted bot acting for the owner, strict",
        _bound(mode="strict", person=OWNER, bot=BOT),
        _skip("owner"),
        _skip("identity"),
    ),
    Case(
        "a trusted bot acting for the owner by attribution",
        _bound(mode="attribution", person=OWNER, bot=BOT),
        _skip("owner"),
        _skip("identity"),
    ),
    Case("a bot's own token", _bound(bot=BOT), _skip("identity"), _skip("identity")),
    Case("no reach bound", None, _skip("identity"), _skip("identity")),
)


def _live(bound: reach.Reach | None) -> LiveReach:
    """The broker's reach of a request whose transport bound `bound`."""
    auth = principal("viewer", org=ORG, subject=OWNER, service_account=False)
    if bound is None:
        return broker.request_reach(auth)
    with reach.bound(bound):
        return broker.request_reach(auth)


async def _view(bound: reach.Reach | None) -> ReachView:
    view = await _live(bound).view()
    assert view is not None
    return view


@pytest.mark.parametrize("case", CASES, ids=lambda c: c.name)
async def test_whom_a_person_leg_runs_as(case: Case) -> None:
    view = await _view(case.bound)
    assert identity_for("connected", view, owner=OWNER) == case.connected
    assert identity_for("obo", view, owner=OWNER) == case.obo


@pytest.mark.parametrize("case", CASES, ids=lambda c: c.name)
@pytest.mark.parametrize("mode", ["service", "none"])
async def test_a_service_or_unauthenticated_leg_runs_for_every_caller(
    case: Case, mode: typing.Literal["service", "none"]
) -> None:
    assert identity_for(mode, await _view(case.bound), owner=OWNER) == LegIdentity(run=True)


def test_the_reach_carries_the_bound_requests_identity() -> None:
    bound = _bound(mode="delegated", person=OWNER, bot=BOT, delegation_id=CONSENT)
    live = _live(bound)
    assert (live.mode, live.person, live.bot, live.delegation_id) == (
        "delegated",
        OWNER,
        BOT,
        CONSENT,
    )
    alone = _live(None)
    assert (alone.mode, alone.person, alone.bot, alone.delegation_id) == ("", "", "", "")


def test_an_owner_with_no_handle_never_matches_a_request_with_no_person() -> None:
    nobody = ReachView(mode="own")
    assert identity_for("connected", nobody, owner="") == LegIdentity(run=False, reason="identity")


async def test_an_email_spelling_of_the_owner_runs_as_the_owner(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    asked: list[str] = []

    async def canonical_subject(org: str, subject: str, **kw: Any) -> str:
        asked.append(subject)
        await asyncio.sleep(0)
        return OWNER if subject == "alice@example.com" else subject

    monkeypatch.setattr("server.auth.aliases.canonical_subject", canonical_subject)
    live = _live(_bound(person="alice@example.com"))
    first, second = await asyncio.gather(live.view(), live.view())
    assert first is second and first is not None
    assert identity_for("connected", first, owner=OWNER) == LegIdentity(run=True, person=OWNER)
    # Read once for the request, also when legs ask at once.
    assert asked == ["alice@example.com"]


def test_the_owner_and_credential_reasons_have_words() -> None:
    assert {"owner", "identity", "credential"} <= LEG_REASONS <= set(REASON_WORDS)
    assert {"owner", "identity"} <= NARROWING_REASONS
    assert "credential" not in NARROWING_REASONS


def test_the_engine_context_holds_no_token_reach_or_request_header() -> None:
    """Fails when a field a runner reads could carry the caller's token, reach or request
    headers: whom it runs as is `identity`, and its only bearer the grant it signs."""
    hints = typing.get_type_hints(LegContext)
    for f in dataclasses.fields(LegContext):
        hint, name = hints[f.name], f.name.lower()
        assert not any(t in str(hint) for t in ("AuthInfo", "Reach")), f.name
        if hint is str:
            assert "token" not in name and "bearer" not in name, f.name
        assert not (name == "headers" or typing.get_origin(hint) is Mapping), f.name
    assert hints["identity"] is LegIdentity


# ---- the broker -------------------------------------------------------------------------


@pytest.fixture
def engine(monkeypatch: pytest.MonkeyPatch) -> ScriptedEngine:
    audit_rows(monkeypatch)
    return ScriptedEngine()


async def _run(engine: ScriptedEngine, reg: Registration, live: LiveReach) -> Any:
    [result] = await broker.run([leg(reg, engine, op=operation())], time.monotonic() + 2, live)
    return result


async def test_a_connected_leg_runs_only_in_its_owners_own_session(
    engine: ScriptedEngine,
) -> None:
    reg = registration(credential_mode="connected", owner=OWNER)
    for bound in (_bound(person="bob"), _bound(mode="strict", person=OWNER, bot=BOT)):
        result = await _run(engine, reg, _live(bound))
        assert (result.state, result.reason) == ("skipped", "owner")
    result = await _run(engine, reg, _live(_bound(bot=BOT)))
    assert (result.state, result.reason) == ("skipped", "identity")
    assert engine.calls["live:docs"] == 0
    result = await _run(engine, reg, _live(_bound(person=OWNER)))
    assert result.state == "searched"
    ctx = engine.contexts["live:docs"]
    assert ctx.identity == LegIdentity(run=True, person=OWNER) and ctx.hop_grant is None


@pytest.mark.parametrize("mode", ["connected", "obo"])
async def test_looms_own_legs_never_run_as_a_person(
    engine: ScriptedEngine, mode: typing.Literal["connected", "obo"]
) -> None:
    reg = registration(credential_mode=mode, owner=OWNER)
    [result] = await broker.run_service_legs([leg(reg, engine)], time.monotonic() + 2)
    assert (result.state, result.reason) == ("skipped", "identity")
    assert engine.calls["live:docs"] == 0


async def test_a_person_who_cannot_be_named_runs_no_leg(
    engine: ScriptedEngine, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def unreadable(org: str, subject: str, **kw: Any) -> str:
        raise ConnectionError("directory")

    monkeypatch.setattr("server.auth.aliases.canonical_subject", unreadable)
    reg = registration(credential_mode="connected", owner=OWNER)
    result = await _run(engine, reg, _live(_bound(person="alice@example.com")))
    assert (result.state, result.reason) == ("unavailable", "reach_unverified")
    assert engine.calls["live:docs"] == 0


@pytest.fixture
def key_pair(monkeypatch: pytest.MonkeyPatch) -> tuple[str, str]:
    """An `obo` registration's key pair, its private half sealed in the stored row the
    broker reads."""
    private, public = hop_grant.new_key()
    sealed = seal(CREDENTIAL_PURPOSE, private)

    async def leg_row(reg: Registration) -> SimpleNamespace:
        return SimpleNamespace(credential_enc=sealed)

    monkeypatch.setattr(registrations, "leg_row", leg_row)
    return private, public


async def test_an_obo_leg_signs_a_new_grant_for_each_request(
    engine: ScriptedEngine, key_pair: tuple[str, str]
) -> None:
    reg = registration(credential_mode="obo", active_spec="d" * 64)
    bound = _bound(mode="delegated", person=OWNER, bot=BOT, delegation_id=CONSENT)
    result = await _run(engine, reg, _live(bound))
    assert result.state == "searched"
    ctx = engine.contexts["live:docs"]
    assert ctx.identity == LegIdentity(run=True, person=OWNER, bot="helper")
    assert ctx.hop_grant is not None
    key = hop_grant.private_key(key_pair[0]).public_key()
    grants = [
        hop_grant.verify(
            ctx.hop_grant(),
            key=key,
            issuer=hop_grant.issuer(),
            audience=hop_grant.audience_of(reg.source_id),
        )
        for _ in range(2)
    ]
    first, second = grants
    assert (first.org, first.person, first.bot, first.audience) == (ORG, OWNER, "helper", "")
    assert first.operation == f"docs@{'d' * 64}/recent"
    assert first.request_id == ctx.request_id
    assert 1 <= first.exp - first.iat <= hop_grant.MAX_HOP_GRANT_S
    assert first.jti != second.jti


async def test_an_obo_leg_whose_key_cannot_be_read_sends_nothing(
    engine: ScriptedEngine, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def unsealable(reg: Registration) -> SimpleNamespace:
        return SimpleNamespace(credential_enc="not-a-sealed-key")

    monkeypatch.setattr(registrations, "leg_row", unsealable)
    reg = registration(credential_mode="obo")
    result = await _run(engine, reg, _live(_bound(person=OWNER)))
    assert (result.state, result.reason) == ("unavailable", "credential")
    assert engine.calls["live:docs"] == 0


async def test_an_obo_leg_whose_row_the_store_cannot_read_sends_nothing(
    engine: ScriptedEngine, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def down(reg: Registration) -> SimpleNamespace:
        raise ConnectionError("the store did not answer")

    monkeypatch.setattr(registrations, "leg_row", down)
    result = await _run(engine, registration(credential_mode="obo"), _live(_bound(person=OWNER)))
    # A store blip is no unreadable key: no `credential` reason sends an admin to re-add it.
    assert (result.state, result.reason) == ("unavailable", None)
    assert engine.calls["live:docs"] == 0


async def test_an_obo_leg_on_a_replaced_registration_sends_nothing(
    engine: ScriptedEngine, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def replaced(reg: Registration) -> SimpleNamespace:
        raise LegFailure("unavailable", "registration_refused", breaker=False)

    monkeypatch.setattr(registrations, "leg_row", replaced)
    result = await _run(engine, registration(credential_mode="obo"), _live(_bound(person=OWNER)))
    assert (result.state, result.reason) == ("unavailable", "registration_refused")
    assert engine.calls["live:docs"] == 0


async def test_a_headless_obo_leg_reads_no_key(
    engine: ScriptedEngine, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def never(reg: Registration) -> SimpleNamespace:
        raise AssertionError("a skipped leg reads no key")

    monkeypatch.setattr(registrations, "leg_row", never)
    result = await _run(engine, registration(credential_mode="obo"), _live(_bound(bot=BOT)))
    assert (result.state, result.reason) == ("skipped", "identity")

"""Whom a live leg runs as: a `connected` leg only in its owner's own sign-in session or
under the owner's personal agent token signed with `live_accounts`, an `obo` leg only for a
person, their personal agent token or a bot holding their delegation, and the runner sees
that answer and a grant signer, never the caller's token."""

from __future__ import annotations

import asyncio
import dataclasses
import time
import typing
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

import pytest

from server.auth import reach
from server.auth.jwt import AuthInfo
from server.core.errors import AuthInsufficientError
from server.core.read_envelope import (
    ABSENCE_SENTENCE,
    LEG_REASONS,
    NARROWING_REASONS,
    REASON_WORDS,
    LegCoverage,
    present_coverage,
)
from server.core.secrets_at_rest import SealingUnavailable, seal
from server.knowledge.app import connected_accounts
from server.live.app import broker, registrations
from server.live.app.reach import LiveReach
from server.live.domain import hop_grant
from server.live.domain.leg_identity import LegIdentity, ReachView, identity_for
from server.live.domain.model import LegContext, LegFailure, Registration, SourceRow
from server.live.store.sources import CREDENTIAL_PURPOSE
from server.operations.base import Role
from server.settings import settings
from tests.fixtures.live.audit import audit_rows
from tests.fixtures.live.clickhouse import source_row
from tests.fixtures.live.engine import ScriptedEngine
from tests.fixtures.live.registrations import leg, operation, registration
from tests.unit.principals import principal

ORG = "acme"
OWNER = "alice"
EMAIL = "alice@example.com"
BOT = "helper"
CONSENT = "c-1"
# A personal agent token's own subject is `sa:<its name>-<hash>`; its bot is that name.
AGENT = "laptop-ab12cd"


@dataclass(frozen=True)
class Case:
    """A request's bound reach, and how a `connected` leg owned by `OWNER` and an `obo`
    leg run for it; `token` the caller's token fields beside the owner's own sign-in
    session's."""

    name: str
    bound: reach.Reach | None
    connected: LegIdentity
    obo: LegIdentity
    token: Mapping[str, Any] = dataclasses.field(default_factory=dict)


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
        "the owner's own session by address for themselves as audience",
        # Naming a person audience reads the person by login handle (`reach._resolved`);
        # the session's subject stays the address.
        _bound(person=OWNER, audience=reach.Audience("user", name=OWNER, sent=EMAIL)),
        LegIdentity(run=True, person=OWNER, audience="user:alice"),
        LegIdentity(run=True, person=OWNER, audience="user:alice"),
        token={"subject": EMAIL},
    ),
    Case(
        "the owner's token with no sign-in session",
        _bound(person=OWNER),
        _skip("owner"),
        _skip("identity"),
        token={"session_id": ""},
    ),
    Case(
        "a token the owner minted",
        _bound(person=OWNER),
        _skip("owner"),
        _skip("identity"),
        token={"creator": OWNER, "parents": ("t-1",)},
    ),
    Case(
        "a token the owner minted that reads as them",
        _bound(person=OWNER),
        _skip("owner"),
        _skip("identity"),
        token={"creator": OWNER, "parents": ("t-1",), "reads_as_creator": True},
    ),
    Case(
        "the owner's session with no issue time",
        _bound(person=OWNER),
        _skip("owner"),
        _skip("identity"),
        token={"issued_at": None},
    ),
    Case(
        "another person's own session",
        _bound(person="bob"),
        _skip("owner"),
        LegIdentity(run=True, person="bob"),
        token={"subject": "bob"},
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


@pytest.fixture(autouse=True)
def sign_in(monkeypatch: pytest.MonkeyPatch) -> None:
    """A server that requires sign-in, where a person's session reads as them, and whose
    directory gives `OWNER` for `EMAIL`."""
    monkeypatch.setattr(settings, "auth_required", True)

    async def canonical_subject(org: str, subject: str, **kw: Any) -> str:
        return OWNER if subject == EMAIL else subject

    monkeypatch.setattr("server.auth.aliases.canonical_subject", canonical_subject)


def _token(subject: str = OWNER, **fields: Any) -> AuthInfo:
    """`subject`'s own sign-in session, with `fields` over it."""
    fields.setdefault("session_id", "s-1")
    fields.setdefault("issued_at", int(time.time()))
    return principal("viewer", org=ORG, subject=subject, service_account=False, **fields)


def _live(bound: reach.Reach | None, auth: AuthInfo | None = None) -> LiveReach:
    """The broker's reach of a request whose transport bound `bound`, by default for the
    owner's own sign-in session."""
    auth = auth or _token()
    if bound is None:
        return broker.request_reach(auth)
    with reach.bound(bound):
        return broker.request_reach(auth)


async def _view(bound: reach.Reach | None, **token: Any) -> ReachView:
    view = await _live(bound, _token(**token)).view()
    assert view is not None
    return view


@pytest.mark.parametrize("case", CASES, ids=lambda c: c.name)
async def test_whom_a_person_leg_runs_as(case: Case) -> None:
    view = await _view(case.bound, **case.token)
    assert identity_for("connected", view, owner=OWNER) == case.connected
    assert identity_for("obo", view, owner=OWNER) == case.obo


@pytest.mark.parametrize("case", CASES, ids=lambda c: c.name)
@pytest.mark.parametrize("mode", ["service", "none"])
async def test_a_service_or_unauthenticated_leg_runs_for_every_caller(
    case: Case, mode: typing.Literal["service", "none"]
) -> None:
    view = await _view(case.bound, **case.token)
    assert identity_for(mode, view, owner=OWNER) == LegIdentity(run=True)


def _agent(creator: str = OWNER, **fields: Any) -> AuthInfo:
    """`creator`'s personal agent token ("My coding agent"), made from their sign-in and
    reading as them, with `live_accounts` unless `fields` say otherwise."""
    now = int(time.time())
    claims: dict[str, Any] = {
        "creator": creator,
        "reads_as_creator": True,
        "live_accounts": True,
        "parents": ("t-1",),
        "parent_subjects": (creator,),
        "parent_iats": (now,),
        "issued_at": now,
        **fields,
    }
    return principal("viewer", org=ORG, subject=f"sa:{AGENT}", **claims)


@dataclass(frozen=True)
class AgentCase:
    """A token made from a person's sign-in, read with the reach the transport binds for
    it (`reach.for_token`), and how a `connected` leg owned by `OWNER` and an `obo` leg run
    for it."""

    name: str
    token: AuthInfo
    connected: LegIdentity
    obo: LegIdentity


AGENT_CASES: tuple[AgentCase, ...] = (
    AgentCase(
        "the owner's personal agent token",
        _agent(),
        LegIdentity(run=True, person=OWNER),
        LegIdentity(run=True, person=OWNER, bot=AGENT),
    ),
    AgentCase(
        "the owner's personal agent token minted with live accounts off",
        _agent(live_accounts=False),
        _skip("identity"),
        _skip("identity"),
    ),
    AgentCase(
        "another person's personal agent token",
        _agent("bob"),
        _skip("owner"),
        LegIdentity(run=True, person="bob", bot=AGENT),
    ),
    AgentCase(
        "a Standard token the owner made",
        _agent(reads_as_creator=False, live_accounts=False),
        _skip("identity"),
        _skip("identity"),
    ),
    AgentCase(
        "a Standard token that claims live accounts",
        _agent(reads_as_creator=False),
        _skip("identity"),
        _skip("identity"),
    ),
    AgentCase(
        "a child the personal agent token delegated",
        _agent(
            reads_as_creator=False,
            live_accounts=False,
            parents=("t-1", "t-2"),
            parent_subjects=(OWNER, f"sa:{AGENT}"),
        ),
        _skip("identity"),
        _skip("identity"),
    ),
    AgentCase(
        "the owner's personal agent token with no issue time",
        _agent(issued_at=None),
        _skip("identity"),
        _skip("identity"),
    ),
    AgentCase(
        "the owner's personal agent token acting for another person",
        _agent(impersonated_by="bob"),
        _skip("identity"),
        _skip("identity"),
    ),
)


@pytest.mark.parametrize("case", AGENT_CASES, ids=lambda c: c.name)
async def test_whom_a_person_leg_runs_as_under_a_token_made_from_a_sign_in(
    case: AgentCase,
) -> None:
    view = await _live(reach.for_token(case.token, ORG), case.token).view()
    assert view is not None
    assert identity_for("connected", view, owner=OWNER) == case.connected
    assert identity_for("obo", view, owner=OWNER) == case.obo


async def test_a_personal_agent_token_minted_without_the_claim_runs_no_person_leg() -> None:
    """A token minted before `live_accounts` existed, or by a build that does not sign it,
    carries no claim: it reads as its creator and runs neither mode."""
    from server.auth.jwt import mint_token, verify_token

    old = verify_token(
        mint_token(
            f"sa:{AGENT}",
            ORG,
            ["*"],
            ["writer"],
            creator=OWNER,
            parents=["t-1"],
            parent_subjects=[OWNER],
            parent_iats=[int(time.time())],
            reads_as_creator=True,
        )
    )
    assert old.reads_as_creator and not old.live_accounts
    view = await _live(reach.for_token(old, ORG), old).view()
    assert view is not None and view.live_creator == ""
    assert identity_for("connected", view, owner=OWNER) == _skip("identity")
    assert identity_for("obo", view, owner=OWNER) == _skip("identity")


def test_the_reach_carries_the_bound_requests_identity() -> None:
    bound = _bound(mode="delegated", person=OWNER, bot=BOT, delegation_id=CONSENT)
    live = _live(bound)
    assert (live.mode, live.person, live.acting_bot, live.delegation_id) == (
        "delegated",
        OWNER,
        BOT,
        CONSENT,
    )
    alone = _live(None)
    assert (alone.mode, alone.person, alone.acting_bot, alone.delegation_id) == ("", "", "", "")


def test_an_owner_with_no_handle_never_matches_a_request_with_no_person() -> None:
    nobody = ReachView(mode="own")
    assert identity_for("connected", nobody, owner="") == LegIdentity(run=False, reason="identity")


@pytest.fixture
def directory(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """The spellings the directory is asked for; it gives `OWNER` for the owner's
    address."""
    asked: list[str] = []

    async def canonical_subject(org: str, subject: str, **kw: Any) -> str:
        asked.append(subject)
        await asyncio.sleep(0)
        return OWNER if subject == EMAIL else subject

    monkeypatch.setattr("server.auth.aliases.canonical_subject", canonical_subject)
    return asked


async def test_an_email_spelling_of_the_owner_runs_as_the_owner(directory: list[str]) -> None:
    bound = _bound(person=EMAIL)
    with reach.bound(bound):
        live = broker.request_reach(_token(EMAIL))
        first, second = await asyncio.gather(live.view(), live.view())
    assert first is second and first is not None
    assert identity_for("connected", first, owner=OWNER) == LegIdentity(run=True, person=OWNER)
    # Read once for the request, also when legs ask at once.
    assert directory == [EMAIL]


async def test_the_person_is_named_once_for_the_connected_account_check_and_the_broker(
    directory: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    async def standing(*args: Any) -> None:
        return None

    monkeypatch.setattr(connected_accounts, "_standing", standing)
    auth = _token(EMAIL)
    with reach.bound(_bound(person=EMAIL)):
        assert await connected_accounts.own_subject(auth) == (ORG, OWNER)
        view = await broker.request_reach(auth).view()
    assert view is not None and view.signed_in
    assert directory == [EMAIL]


async def test_a_personal_agent_token_reads_its_creators_accounts_and_drives_none(
    directory: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a personal agent token with `live_accounts` cannot name its creator for a
    live read of their connected accounts, when it can name them to connect, add or probe
    one (`own_subject`), or when a token without the claim reads one."""
    checked: list[tuple[str, str, int, tuple[str, ...]]] = []

    async def standing(org: str, subject: str, since: int, keys: tuple[str, ...] = ()) -> None:
        checked.append((org, subject, since, keys))

    monkeypatch.setattr(connected_accounts, "_standing", standing)
    agent = _agent(token_id="jti-agent")
    with reach.bound(reach.for_token(agent, ORG)):
        assert await connected_accounts.reading_subject(agent) == (ORG, OWNER)
        with pytest.raises(AuthInsufficientError):
            await connected_accounts.own_subject(agent)
    # The person's standing and the token's own lineage, from its oldest issue time.
    assert checked == [(ORG, OWNER, min(agent.parent_iats), (f"sa:{AGENT}", "jti-agent", "t-1"))]
    for token in (
        _agent(live_accounts=False),
        _agent(reads_as_creator=False),
        _agent(issued_at=None),
    ):
        with reach.bound(reach.for_token(token, ORG)), pytest.raises(AuthInsufficientError):
            await connected_accounts.reading_subject(token)
    # The owner's own sign-in session reads them as before.
    with reach.bound(_bound(person=OWNER)):
        assert await connected_accounts.reading_subject(_token()) == (ORG, OWNER)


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
    assert hints["identity"] == LegIdentity | None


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
    for live in (
        _live(_bound(person="bob")),
        _live(_bound(mode="strict", person=OWNER, bot=BOT)),
        _live(_bound(person=OWNER), _token(session_id="")),
    ):
        result = await _run(engine, reg, live)
        assert (result.state, result.reason) == ("skipped", "owner")
    result = await _run(engine, reg, _live(_bound(bot=BOT)))
    assert (result.state, result.reason) == ("skipped", "identity")
    assert engine.calls["live:docs"] == 0
    result = await _run(engine, reg, _live(_bound(person=OWNER)))
    assert result.state == "searched"
    ctx = engine.contexts["live:docs"]
    assert ctx.identity == LegIdentity(run=True, person=OWNER) and ctx.hop_grant is None


async def test_a_connected_leg_runs_under_its_owners_personal_agent_token(
    engine: ScriptedEngine,
) -> None:
    reg = registration(credential_mode="connected", owner=OWNER)
    for token, why in (
        (_agent(live_accounts=False), "identity"),
        (_agent(reads_as_creator=False, live_accounts=False), "identity"),
        (_agent("bob"), "owner"),
    ):
        result = await _run(engine, reg, _live(reach.for_token(token, ORG), token))
        assert (result.state, result.reason) == ("skipped", why)
    assert engine.calls["live:docs"] == 0
    agent = _agent()
    result = await _run(engine, reg, _live(reach.for_token(agent, ORG), agent))
    assert result.state == "searched"
    ctx = engine.contexts["live:docs"]
    assert ctx.identity == LegIdentity(run=True, person=OWNER) and ctx.hop_grant is None


@pytest.mark.parametrize(
    "audience",
    [
        reach.Audience("user", name=OWNER, sent="user:alice"),
        reach.Audience("group", name="eng", sent="group:eng"),
        reach.Audience("everyone", sent="everyone"),
    ],
    ids=["its_creator", "a_group", "everyone"],
)
@pytest.mark.parametrize("mode", ["connected", "obo"])
async def test_a_personal_agent_token_under_an_audience_runs_no_person_leg(
    engine: ScriptedEngine,
    monkeypatch: pytest.MonkeyPatch,
    audience: reach.Audience,
    mode: typing.Literal["connected", "obo"],
) -> None:
    """A personal agent token reads as no person of its own, so every audience narrows
    it, its creator's included: a person's account reads as one person, never for an
    audience, even where the audience reads the namespace too."""
    agent = _agent()
    bound = dataclasses.replace(reach.for_token(agent, ORG), audience=audience)
    assert bound.narrowed
    live = _live(bound, agent)

    async def both_read(namespace: str, role: Role = Role.VIEWER) -> bool:
        return True

    monkeypatch.setattr(live, "admits", both_read)
    result = await _run(engine, registration(credential_mode=mode, owner=OWNER), live)
    assert (result.state, result.reason) == ("skipped", "audience")
    assert engine.calls["live:docs"] == 0


@pytest.mark.parametrize(
    "case", [c for c in CASES if c.connected == _skip("owner")], ids=lambda c: c.name
)
async def test_a_connected_leg_skipped_with_owner_reads_the_same_whoever_asked(
    engine: ScriptedEngine, case: Case
) -> None:
    """The coverage sentence of a connected leg skipped with `owner` holds for another
    person and for the owner through another token or a bot alike: it never calls the
    owner's own account another person's."""
    reg = registration(credential_mode="connected", owner=OWNER)
    result = await _run(engine, reg, _live(case.bound, _token(**case.token)))
    skipped = LegCoverage(
        leg=f"live:{result.source_name}", state=result.state, reason=result.reason
    )
    cov = present_coverage([skipped], empty=True, view="full")
    assert cov.complete
    assert cov.summary == (
        "Searched nothing. Skipped by the request: live source docs (a connected account "
        f"read only as its owner). {ABSENCE_SENTENCE}"
    )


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


async def test_a_runner_reads_an_obo_row_without_its_key(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fails when engine code reads an `obo` row's sealed key, which its login would send
    upstream as a password: only the broker reads it, to sign the grants."""
    reg = registration(credential_mode="obo")
    sealed = seal(CREDENTIAL_PURPOSE, hop_grant.new_key()[0])
    stored = source_row(reg, credential_mode="obo", credential_enc=sealed)

    async def row(*args: Any, **kw: Any) -> SourceRow:
        return stored

    monkeypatch.setattr(registrations, "row", row)
    assert (await registrations.leg_row(reg)).credential_enc == ""
    assert await registrations.sealed_key(reg) == sealed
    service = source_row(reg)
    assert registrations.engine_row(service) is service


@pytest.fixture
def key_pair(monkeypatch: pytest.MonkeyPatch) -> tuple[str, str]:
    """An `obo` registration's key pair, its private half sealed in the stored row the
    broker reads."""
    private, public = hop_grant.new_key()
    sealed = seal(CREDENTIAL_PURPOSE, private)

    async def sealed_key(reg: Registration) -> str:
        return sealed

    monkeypatch.setattr(registrations, "sealed_key", sealed_key)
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


async def test_an_obo_leg_under_a_personal_agent_token_names_the_token_as_its_bot(
    engine: ScriptedEngine, key_pair: tuple[str, str]
) -> None:
    reg = registration(credential_mode="obo", active_spec="d" * 64)
    agent = _agent()
    result = await _run(engine, reg, _live(reach.for_token(agent, ORG), agent))
    assert result.state == "searched"
    ctx = engine.contexts["live:docs"]
    assert ctx.identity == LegIdentity(run=True, person=OWNER, bot=AGENT)
    assert ctx.hop_grant is not None
    grant = hop_grant.verify(
        ctx.hop_grant(),
        key=hop_grant.private_key(key_pair[0]).public_key(),
        issuer=hop_grant.issuer(),
        audience=hop_grant.audience_of(reg.source_id),
    )
    assert (grant.org, grant.person, grant.bot, grant.audience) == (ORG, OWNER, AGENT, "")


async def test_an_obo_leg_whose_key_cannot_be_read_sends_nothing(
    engine: ScriptedEngine, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def unsealable(reg: Registration) -> str:
        return "not-a-sealed-key"

    monkeypatch.setattr(registrations, "sealed_key", unsealable)
    reg = registration(credential_mode="obo")
    result = await _run(engine, reg, _live(_bound(person=OWNER)))
    assert (result.state, result.reason) == ("unavailable", "credential")
    assert engine.calls["live:docs"] == 0


async def test_an_obo_leg_whose_row_the_store_cannot_read_sends_nothing(
    engine: ScriptedEngine, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def down(reg: Registration) -> str:
        raise ConnectionError("the store did not answer")

    monkeypatch.setattr(registrations, "sealed_key", down)
    result = await _run(engine, registration(credential_mode="obo"), _live(_bound(person=OWNER)))
    # A store blip is no unreadable key: no `credential` reason sends an admin to re-add it.
    assert (result.state, result.reason) == ("unavailable", None)
    assert engine.calls["live:docs"] == 0


@pytest.mark.usefixtures("key_pair")
async def test_an_obo_leg_whose_sealing_root_is_not_unwrapped_fails_alone(
    engine: ScriptedEngine, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a key that waits for the key manager fails the whole run, or leaves the
    run's other legs without their audit rows."""

    def waiting(sealed: str) -> typing.NoReturn:
        raise SealingUnavailable()

    monkeypatch.setattr(registrations, "signing_key", waiting)
    rows = audit_rows(monkeypatch)
    legs = [
        leg(registration("signed", credential_mode="obo"), engine, op=operation()),
        leg(registration(), engine, op=operation()),
    ]
    signed, service = await broker.run(legs, time.monotonic() + 2, _live(_bound(person=OWNER)))
    # The key is intact: no `credential` reason sends an admin to replace it.
    assert (signed.state, signed.reason) == ("unavailable", None)
    assert engine.calls["live:signed"] == 0
    assert service.state == "searched"
    assert [(r["subject"]["source_name"], r["subject"]["state"]) for r in rows] == [
        ("signed", "unavailable"),
        ("docs", "searched"),
    ]


async def test_an_obo_leg_on_a_replaced_registration_sends_nothing(
    engine: ScriptedEngine, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def replaced(reg: Registration) -> str:
        raise LegFailure("unavailable", "registration_refused", breaker=False)

    monkeypatch.setattr(registrations, "sealed_key", replaced)
    result = await _run(engine, registration(credential_mode="obo"), _live(_bound(person=OWNER)))
    assert (result.state, result.reason) == ("unavailable", "registration_refused")
    assert engine.calls["live:docs"] == 0


@pytest.fixture
def key_reads(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """The registrations whose sealed key the broker read: an error raised there would end
    the leg `unavailable`, so the reads are counted instead."""
    reads: list[str] = []

    async def sealed_key(reg: Registration) -> str:
        reads.append(reg.source_id)
        return ""

    monkeypatch.setattr(registrations, "sealed_key", sealed_key)
    return reads


async def test_a_headless_obo_leg_reads_no_key(
    engine: ScriptedEngine, key_reads: list[str]
) -> None:
    result = await _run(engine, registration(credential_mode="obo"), _live(_bound(bot=BOT)))
    assert (result.state, result.reason) == ("skipped", "identity")
    assert key_reads == []


async def test_an_obo_leg_of_another_org_reads_not_found_and_no_key(
    engine: ScriptedEngine, key_reads: list[str]
) -> None:
    """Fails when a person's leg on another org's registration signs a grant, or answers
    other than a missing registration."""
    reg = registration(org="globex", credential_mode="obo")
    result = await _run(engine, reg, _live(_bound(person=OWNER)))
    assert (result.state, result.reason) == ("not_found", None)
    assert key_reads == [] and engine.calls["live:docs"] == 0

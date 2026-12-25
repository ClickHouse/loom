"""Whom a person's live leg of a mapped operation reads as through the broker, which asks
`identity_for` under the leg's own credential mode before the leg starts, from the reach
`request_reach` builds under the bound `Reach` (`test_live_leg_identity.CASES`). Each
caller reads with their own account, so the broker names the caller as its owner; a leg
it skips sends nothing, and its audit row names the operation's mode."""

from __future__ import annotations

import time
from dataclasses import dataclass, replace
from typing import Any

import pytest

from server.auth import aliases
from server.auth import reach as auth_reach
from server.live.app import broker
from server.live.app.reach import LiveReach
from server.live.domain.leg_identity import SERVICE, LegIdentity, ReachView
from server.live.domain.model import CredentialMode, Leg
from tests.fixtures.live.audit import audit_rows, drained
from tests.fixtures.live.engine import ScriptedEngine
from tests.fixtures.live.registrations import ScriptedReach, leg, operation, reach, registration
from tests.unit.test_live_leg_identity import AGENT, CASES, ORG, _agent, _live, _token
from tests.unit.test_live_leg_identity import sign_in as sign_in  # the autouse fixture

# Each caller of the identity table, by its name there.
CALLERS = {case.name: case for case in CASES}
# What the broker reads of whom a request reads as.
_IDENTITY = (
    "mode",
    "person",
    "acting_bot",
    "delegation_id",
    "signed_in_subject",
    "live_creator",
    "audience",
)


@pytest.fixture
def engine() -> ScriptedEngine:
    return ScriptedEngine()


@pytest.fixture
def rows(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    return audit_rows(monkeypatch)


@dataclass(eq=False)
class _Caller(ScriptedReach):
    """A reach that admits every namespace and names whom the request reads as by login
    handle, as the broker's own does (`LiveReach.view`)."""

    async def view(self) -> ReachView | None:
        return await LiveReach.view(self)


def _admitting(live: LiveReach) -> ScriptedReach:
    """`live`, as `request_reach` built it, on a reach that admits every namespace."""
    return _Caller(
        org=live.org,
        subject=live.subject,
        principal=live.principal,
        **{f: getattr(live, f) for f in _IDENTITY},
    )


def _caller(name: str) -> ScriptedReach:
    """The reach of the named caller's request."""
    case = CALLERS[name]
    return _admitting(_live(case.bound, _token(**case.token)))


def _mapped(op_mode: CredentialMode, engine: ScriptedEngine) -> Leg:
    reg = registration(engine="mapped", credential_mode="service")
    return leg(reg, engine, op=replace(operation(), credential_mode=op_mode))


@pytest.mark.parametrize(
    ("op_mode", "caller", "expected"),
    [
        ("connected", "the owner's own session", LegIdentity(run=True, person="alice")),
        ("connected", "another person's own session", LegIdentity(run=True, person="bob")),
        (
            "connected",
            "the owner's own session by address for themselves as audience",
            LegIdentity(run=True, person="alice", audience="user:alice"),
        ),
        (
            "obo",
            "a bot holding the owner's delegation",
            LegIdentity(run=True, person="alice", bot="helper"),
        ),
        ("obo", "the owner's own session", LegIdentity(run=True, person="alice")),
        ("service", "a bot's own token", SERVICE),
    ],
)
async def test_a_mapped_leg_runs_as_its_caller(
    engine: ScriptedEngine, op_mode: CredentialMode, caller: str, expected: LegIdentity
) -> None:
    one = _mapped(op_mode, engine)
    [result] = await broker.run([one], time.monotonic() + 2, _caller(caller))
    assert result.state == "searched"
    assert engine.contexts[one.id].identity == expected


@pytest.mark.parametrize(
    ("op_mode", "expected"),
    [
        ("connected", LegIdentity(run=True, person="alice")),
        ("obo", LegIdentity(run=True, person="alice", bot=AGENT)),
    ],
)
async def test_a_personal_agent_token_reads_its_creators_own_account(
    engine: ScriptedEngine, op_mode: CredentialMode, expected: LegIdentity
) -> None:
    token = _agent()
    one = _mapped(op_mode, engine)
    caller = _admitting(_live(auth_reach.for_token(token, ORG), token))
    [result] = await broker.run([one], time.monotonic() + 2, caller)
    assert result.state == "searched"
    assert engine.contexts[one.id].identity == expected


@pytest.mark.parametrize(
    ("op_mode", "caller", "reason"),
    [
        ("connected", "the owner's token with no sign-in session", "owner"),
        ("connected", "a token the owner minted", "owner"),
        ("connected", "a bot holding the owner's delegation", "owner"),
        ("connected", "a trusted bot acting for the owner, strict", "owner"),
        ("connected", "a trusted bot acting for the owner by attribution", "owner"),
        ("connected", "a bot's own token", "identity"),
        ("connected", "no reach bound", "identity"),
        ("obo", "a token the owner minted", "identity"),
        ("obo", "a delegation with no consent", "identity"),
        ("obo", "a trusted bot acting for the owner, strict", "identity"),
        ("obo", "a trusted bot acting for the owner by attribution", "identity"),
        ("obo", "a bot's own token", "identity"),
    ],
)
async def test_a_mapped_leg_its_caller_cannot_read_as_sends_nothing(
    engine: ScriptedEngine,
    rows: list[dict[str, Any]],
    op_mode: CredentialMode,
    caller: str,
    reason: str,
) -> None:
    one = _mapped(op_mode, engine)
    [result] = await broker.run([one], time.monotonic() + 2, _caller(caller))
    assert (result.state, result.reason) == ("skipped", reason)
    assert result.credential_mode == op_mode
    assert engine.calls[one.id] == 0
    await drained()
    [row] = [r for r in rows if r["event"] == "live.leg"]
    assert row["subject"]["credential_mode"] == op_mode


async def test_a_headless_caller_on_a_connected_operation_under_a_service_source(
    engine: ScriptedEngine, rows: list[dict[str, Any]]
) -> None:
    one = _mapped("connected", engine)
    [result] = await broker.run([one], time.monotonic() + 2, reach(person=""))
    assert (result.state, result.reason) == ("skipped", "identity")
    assert engine.calls[one.id] == 0
    await drained()
    [row] = [r for r in rows if r["event"] == "live.leg"]
    assert row["subject"]["credential_mode"] == "connected"


async def test_a_person_who_cannot_be_named_runs_no_leg(
    engine: ScriptedEngine, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def canonical_subject(org: str, subject: str, **kw: Any) -> str:
        raise ConnectionError("directory down")

    monkeypatch.setattr(aliases, "canonical_subject", canonical_subject)
    one = _mapped("connected", engine)
    [result] = await broker.run([one], time.monotonic() + 2, _caller("the owner's own session"))
    assert (result.state, result.reason) == ("unavailable", "reach_unverified")
    assert engine.calls[one.id] == 0

"""`live.query` for a bot holding a person's delegation token, through the request's own
reach (`broker.request_reach`) and the whole gate behind it (`authz.row_reach`): a call on
a restricted namespace runs only where the person's live grant and the bot's role both
reach it, and where either does not it answers exactly as an address that names nothing,
never a refusal that tells the namespace holds a source, and no close match names the
source. The grants, the directory and the live sources are the only fakes."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

import pytest

from server.auth import aliases, authz, delegation
from server.auth import reach as auth_reach
from server.auth.context import current_auth, set_current_auth
from server.auth.jwt import verify_token
from server.live.api.models import LiveCallIn, LiveCallResult, LiveQueryInput
from server.live.app import broker, query
from server.live.store import sources
from server.live.store import specs as spec_store
from server.live.store.specs import ActiveOp
from server.operations.base import Role
from tests.fixtures.live.clickhouse import ch_operation
from tests.fixtures.live.handles import RowsEngine, serve
from tests.unit.delegation_tokens import BOT, delegation_token
from tests.unit.restricted_directory import RESTRICTED, RestrictedDirectory

ORG = "acme"
PERSON = "ada@example.com"
OP = ch_operation()
# The live source `events` of each namespace, which serves `OP`.
SOURCES = ((RESTRICTED, "events"), ("team", "events"))
# Taken before `serve` replaces it with a scripted reach.
_REQUEST_REACH = broker.request_reach


@dataclass
class World:
    """The live direct grants, by (namespace, subject), and the engine the legs run on."""

    grants: dict[tuple[str, str], Role]
    engine: RowsEngine


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> World:
    """The person reads `team`. In the directory `RESTRICTED` is the org's one restricted
    namespace, and the person's account is active with no other spelling. Each namespace
    holds a ready live source `events` serving `OP`, which close matches list where the
    request's reach admits the namespace."""
    grants = {("team", PERSON): Role.VIEWER}

    async def grant_role_for(org: str, namespace: str, subject: str) -> Role | None:
        return grants.get((namespace, subject)) if org == ORG else None

    async def active(org: str, creator: str) -> bool:
        return (org, creator) == (ORG, PERSON)

    async def alone(org: str, subject: str, **kw: Any) -> list[str]:
        return [subject]

    async def ready_namespaces(org: str, *, limit: int, ch: Any = None) -> list[str]:
        return sorted({ns for ns, _ in SOURCES})

    async def ready_heads(
        org: str, namespaces: Any, *, limit: int, ch: Any = None, **kw: Any
    ) -> tuple[list[dict[str, Any]], int]:
        rows = [
            {"namespace": ns, "source_name": name, "active_spec": "spec-1"}
            for ns, name in SOURCES
            if ns in namespaces
        ]
        return rows, len(rows)

    async def active_operations(org: str, keys: Any, *, ch: Any = None) -> Any:
        return {(ns, name): (ActiveOp(OP, "ok"),) for ns, name, _ in keys}

    monkeypatch.setattr(authz, "grant_role_for", grant_role_for)
    monkeypatch.setattr(authz, "directory", lambda: RestrictedDirectory())
    monkeypatch.setattr(delegation, "creator_account_active", active)
    monkeypatch.setattr(aliases, "subject_aliases", alone)
    engine = RowsEngine({OP.id: [["2026-01-01", 3]]})
    serve(monkeypatch, engine, [OP], namespaces=[ns for ns, _ in SOURCES])
    monkeypatch.setattr(sources, "ready_namespaces", ready_namespaces)
    monkeypatch.setattr(sources, "ready_heads", ready_heads)
    monkeypatch.setattr(spec_store, "active_operations", active_operations)
    monkeypatch.setattr(query, "current_auth", current_auth)
    monkeypatch.setattr(broker, "request_reach", _REQUEST_REACH)
    return World(grants, engine)


async def _ask(
    world: World, *, person_reads: bool, bot_reads: bool
) -> tuple[LiveCallResult, LiveCallResult]:
    """The answers to a call of `OP` on the restricted source and to a missing address in
    `team`, in one request under the person's delegation token for the bot. The bot reaches
    `RESTRICTED` by the role the token carries there (the exchange's cut of the consent to
    the bot's roles) and by a grant of its own; the person by their live grant. Both reach
    `team`."""
    roles = {"team": "viewer"}
    if person_reads:
        world.grants[(RESTRICTED, PERSON)] = Role.VIEWER
    if bot_reads:
        roles[RESTRICTED] = "viewer"
        world.grants[(RESTRICTED, BOT)] = Role.VIEWER
    token = verify_token(delegation_token(PERSON, ORG, ns_roles=roles))
    calls = [
        LiveCallIn(op=f"{RESTRICTED}/events/daily", params={"service": "api"}),
        LiveCallIn(op="team/nowhere/daily", params={"service": "api"}),
    ]
    set_current_auth(token)
    try:
        with auth_reach.bound(auth_reach.for_token(token, ORG)):
            out = await query.handle_live_query(LiveQueryInput(org=ORG, calls=calls))
    finally:
        set_current_auth(None)
    call, missing = out.calls
    return call, missing


def _matches(call: LiveCallResult) -> list[str]:
    """The addresses a `not_found` call lists as close matches, best first."""
    assert call.status == "not_found" and call.rewrite is not None
    return [m["op"] for m in call.rewrite["operations"]]


async def test_a_delegation_runs_a_restricted_live_leg_where_person_and_bot_both_reach_it(
    world: World,
) -> None:
    """Fails when the gate refuses a delegation both sides reach, or when close matches,
    which ask the same gate, leave the source out."""
    call, missing = await _ask(world, person_reads=True, bot_reads=True)
    assert (call.status, call.rows) == ("ok", [{"day": "2026-01-01", "n": 3}])
    assert [leg.registration.namespace for leg in world.engine.calls] == [RESTRICTED]
    assert _matches(missing) == ["team/events/daily", f"{RESTRICTED}/events/daily"]


@pytest.mark.parametrize(
    ("person_reads", "bot_reads"),
    [(False, True), (True, False)],
    ids=["the bot alone", "the person alone"],
)
async def test_a_restricted_live_source_one_side_of_a_delegation_reaches_answers_as_missing(
    world: World, person_reads: bool, bot_reads: bool
) -> None:
    """Fails when the leg runs or a close match names the source for either side alone:
    the delegation would reach more than the person, or more than the admin allows the
    bot. Fails too when the refused call answers otherwise than a missing address in a
    namespace both read, close matches included, or when the gate raises a 403."""
    call, missing = await _ask(world, person_reads=person_reads, bot_reads=bot_reads)
    assert _matches(missing) == ["team/events/daily"]
    assert call.status == "not_found" and world.engine.calls == []
    assert call.model_dump(exclude={"id", "op", "rewrite"}) == missing.model_dump(
        exclude={"id", "op", "rewrite"}
    )
    assert call.rewrite is not None and missing.rewrite is not None
    assert (
        call.rewrite["text"].replace(f"{RESTRICTED}/events", "team/nowhere")
        == missing.rewrite["text"]
    )
    assert call.rewrite["operations"] == missing.rewrite["operations"]

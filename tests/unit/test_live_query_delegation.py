"""`live.query` for a bot holding a person's delegation token, through the request's own
reach (`broker.request_reach`) and the whole gate behind it (`authz.row_reach`): a call on
a restricted namespace runs only where the person's live grant and the bot's role both
reach it, and where either does not it answers exactly as an address that names nothing,
never a refusal that tells the namespace holds a source. The grants, the directory and the
live source are the only fakes."""

from __future__ import annotations

from typing import Any

import pytest

from server.auth import aliases, authz, delegation
from server.auth import reach as auth_reach
from server.auth.context import current_auth, set_current_auth
from server.auth.jwt import verify_token
from server.live.api.models import LiveCallIn, LiveQueryInput
from server.live.app import broker, query
from server.operations.base import Role
from tests.fixtures.live.clickhouse import ch_operation
from tests.fixtures.live.handles import RowsEngine, serve
from tests.unit.delegation_tokens import BOT, delegation_token
from tests.unit.restricted_directory import RESTRICTED, RestrictedDirectory

ORG = "acme"
PERSON = "ada@example.com"
OP = ch_operation()
# Taken before `serve` replaces it with a scripted reach.
_REQUEST_REACH = broker.request_reach


@pytest.fixture
def grants(monkeypatch: pytest.MonkeyPatch) -> dict[tuple[str, str], Role]:
    """The live direct grants, by (namespace, subject): the person reads `team`. In the
    directory `RESTRICTED` is the org's one restricted namespace, and the person's account
    is active with no other spelling."""
    held = {("team", PERSON): Role.VIEWER}

    async def grant_role_for(org: str, namespace: str, subject: str) -> Role | None:
        return held.get((namespace, subject)) if org == ORG else None

    async def active(org: str, creator: str) -> bool:
        return (org, creator) == (ORG, PERSON)

    async def alone(org: str, subject: str, **kw: Any) -> list[str]:
        return [subject]

    monkeypatch.setattr(authz, "grant_role_for", grant_role_for)
    monkeypatch.setattr(authz, "directory", lambda: RestrictedDirectory())
    monkeypatch.setattr(delegation, "creator_account_active", active)
    monkeypatch.setattr(aliases, "subject_aliases", alone)
    return held


@pytest.mark.parametrize(
    ("person_reads", "bot_reads"),
    [(True, True), (False, True), (True, False)],
    ids=["both", "the bot alone", "the person alone"],
)
async def test_a_delegation_runs_a_restricted_live_leg_only_where_person_and_bot_both_reach_it(
    monkeypatch: pytest.MonkeyPatch,
    grants: dict[tuple[str, str], Role],
    person_reads: bool,
    bot_reads: bool,
) -> None:
    """The bot reaches `RESTRICTED` by the role the token carries there (the exchange's
    cut of the consent to the bot's roles) and by a grant of its own; the person by their
    live grant. Fails when the leg runs for either alone, the delegation reaching more than
    the person or more than the admin allows the bot, when a refused call answers otherwise
    than a missing address in a namespace both read, or when the gate raises a 403."""
    roles = {"team": "viewer"}
    if person_reads:
        grants[(RESTRICTED, PERSON)] = Role.VIEWER
    if bot_reads:
        roles[RESTRICTED] = "viewer"
        grants[(RESTRICTED, BOT)] = Role.VIEWER
    token = verify_token(delegation_token(PERSON, ORG, ns_roles=roles))
    engine = RowsEngine({OP.id: [["2026-01-01", 3]]})
    serve(monkeypatch, engine, [OP], namespaces=(RESTRICTED, "team"))
    monkeypatch.setattr(query, "current_auth", current_auth)
    monkeypatch.setattr(broker, "request_reach", _REQUEST_REACH)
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
    assert missing.status == "not_found"
    if person_reads and bot_reads:
        assert (call.status, call.rows) == ("ok", [{"day": "2026-01-01", "n": 3}])
        assert [leg.registration.namespace for leg in engine.calls] == [RESTRICTED]
        return
    assert call.status == "not_found" and engine.calls == []
    assert call.model_dump(exclude={"id", "op", "rewrite"}) == missing.model_dump(
        exclude={"id", "op", "rewrite"}
    )
    assert call.rewrite is not None and missing.rewrite is not None
    assert (
        call.rewrite["text"].replace(f"{RESTRICTED}/events", "team/nowhere")
        == missing.rewrite["text"]
    )
    assert call.rewrite["operations"] == missing.rewrite["operations"]

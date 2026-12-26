# ruff: noqa: F811 — the `world` fixture is imported and named in signatures
"""The mapped runner reads as exactly whom `identity_for` names: for every caller of the
identity table (`test_live_leg_identity.CASES`, each reach built by `request_reach` under
its bound `Reach`, and `AGENT_CASES`, each token made from a person's sign-in under the
reach its transport binds), a person's operation runs or is skipped as the broker's
answer says, with the same person, by login handle, and bot, and a skip it adds is only
for a person with no account, held under the handle `account_owner` names.
Its context holds no token, and its module reads no request, token or delegation of its
own."""

from __future__ import annotations

import dataclasses
import re
from pathlib import Path
from typing import Any

import pytest

from server.auth import reach
from server.knowledge.app.mcp_worker_read import LiveOpScope
from server.live.app.engines import mapped as engine
from server.live.app.reach import LiveReach
from server.live.domain.leg_identity import account_owner, identity_for
from server.live.domain.model import CredentialMode, LegContext
from tests.unit.test_live_leg_identity import (
    AGENT_CASES,
    CASES,
    ORG,
    AgentCase,
    Case,
    _live,
    _token,
)
from tests.unit.test_live_leg_identity import sign_in as sign_in  # the autouse fixture
from tests.unit.test_live_mapped_engine import World, _ctx, _leg, _op, world  # noqa: F401


def _reach_of(case: Case | AgentCase) -> LiveReach:
    """The broker's reach of `case`'s caller: a request under its bound reach, or a token
    made from a sign-in under the reach its transport binds for it."""
    if isinstance(case, AgentCase):
        return _live(reach.for_token(case.token, ORG), case.token)
    return _live(case.bound, _token(**case.token))


@pytest.mark.parametrize("mode", ["connected", "obo"])
@pytest.mark.parametrize("case", [*CASES, *AGENT_CASES], ids=lambda c: c.name)
@pytest.mark.parametrize("account", [True, False], ids=["account", "no-account"])
async def test_the_runner_reads_as_identity_for_says(
    world: World, mode: CredentialMode, case: Case | AgentCase, account: bool
) -> None:
    # As the broker asks for a mapped leg: the caller is the account's owner.
    view = await _reach_of(case).view()
    assert view is not None
    owner = account_owner(view)
    ident = identity_for(mode, view, owner=owner)
    if account and owner:
        world.accounts[owner] = 1
    out = await engine.run(_leg(_op(credential_mode=mode)), _ctx(ident))
    if not ident.run or not account:
        # A skip the runner adds is only for want of the person's account.
        assert (out.state, out.reason) == ("skipped", "identity")
        assert world.channel.calls == []
        return
    [(scope, _)] = world.channel.calls
    assert scope.requester == ident.person
    assert scope.actor == ((ident.bot or None) if mode == "obo" else None)
    assert out.state == "searched"


@pytest.mark.parametrize("cls", [LegContext, LiveOpScope])
def test_the_engine_context_holds_no_token(cls: Any) -> None:
    fields = dataclasses.fields(cls)
    names = {f.name for f in fields}
    assert not names & {"auth", "token", "bearer", "authorization", "headers", "reach"}
    # Each field's annotation as written: no token or reach type among them.
    assert all("AuthInfo" not in str(f.type) and "Reach" not in str(f.type) for f in fields)


def test_the_runner_reads_no_request_of_its_own() -> None:
    source = Path(engine.__file__).read_text()
    for name in ("current_auth", "reach.current", "request_reach", "server.auth.delegation"):
        assert not re.search(rf"\b{re.escape(name)}\b", source), name

# ruff: noqa: F811 — the `world` fixture is imported and named in signatures
"""The mapped runner reads as exactly whom `identity_for` names: for every caller of the
identity table (`test_live_leg_identity.CASES`, each reach built by `request_reach` under
its bound `Reach`), a person's operation runs or is skipped as the broker's answer says,
with the same person, by login handle, and bot, and a skip it adds is only for a person
with no account.
Its context holds no token, and its module reads no request, token or delegation of its
own."""

from __future__ import annotations

import dataclasses
import re
from pathlib import Path
from typing import Any

import pytest

from server.knowledge.app.mcp_worker_read import LiveOpScope
from server.live.app.engines import mapped as engine
from server.live.domain.leg_identity import account_owner, identity_for
from server.live.domain.model import CredentialMode, LegContext
from tests.unit.test_live_leg_identity import CASES, Case, _live, _token
from tests.unit.test_live_leg_identity import sign_in as sign_in  # the autouse fixture
from tests.unit.test_live_mapped_engine import World, _ctx, _leg, _op, world  # noqa: F401


@pytest.mark.parametrize("mode", ["connected", "obo"])
@pytest.mark.parametrize("case", CASES, ids=lambda c: c.name)
@pytest.mark.parametrize("account", [True, False], ids=["account", "no-account"])
async def test_the_runner_reads_as_identity_for_says(
    world: World, mode: CredentialMode, case: Case, account: bool
) -> None:
    # As the broker asks for a mapped leg: the caller is the account's owner.
    view = await _live(case.bound, _token(**case.token)).view()
    assert view is not None
    ident = identity_for(mode, view, owner=account_owner(view))
    if account and view.person:
        world.accounts[view.person] = 1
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

"""The reads that decide an answer's set: the candidates its gate admits under the bound
reach, the audience's fleet gate, and the chat route that binds the reach. A name the
caller cannot read reads as one that does not exist: counted, never named."""

from __future__ import annotations

import asyncio
import inspect
import time
from typing import Any

import pytest

from server.assistant.app import answer_set, routes, runtime
from server.assistant.domain.answer_set import assemble
from server.auth import authz, reach
from server.auth.context import set_current_auth
from server.core.errors import OverloadedError, ValidationError
from server.settings import settings
from tests.unit.test_assistant_authorization import HEADERS, NS, ORG, QUESTION, ROUTE, _caller
from tests.unit.test_assistant_authorization import client as client  # the fixture
from tests.unit.test_assistant_authorization import native_model as native_model  # the fixture
from tests.unit.test_assistant_authorization import world as world  # the fixture
from tests.unit.test_token_mint import _caller as _login
from tests.unit.test_token_mint import grants as grants  # the fixture

READS = {NS, "docs-public", "docs-guides"}
GROUP = reach.Reach(org=ORG, audience=reach.Audience("group", name="g", sent="group:g"))


@pytest.fixture
def gate(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """alice's gate: she reads `READS`; `docs-restricted` exists and she does not read it;
    a name ending `-unverified` cannot be checked. Returns each name the gate was asked."""
    asked: list[str] = []

    async def check(_auth: Any, _role: Any, org: str, namespace: str, **_: Any) -> None:
        asked.append(namespace)
        if namespace.endswith("-unverified"):
            unread = PermissionError("the grant could not be read")
            unread.unverified = True  # type: ignore[attr-defined]  # as `marks_unverified` marks it
            raise unread
        if namespace not in READS:
            raise PermissionError(f"cannot access {org}/{namespace}")

    monkeypatch.setattr(authz, "check_authorized", check)
    return asked


def _resolved(declared: list[str] | None, auth: Any = None) -> tuple[tuple[str, ...], list[str]]:
    asker = auth or _caller()

    async def run() -> tuple[tuple[str, ...], list[str]]:
        set_current_auth(asker)
        names = answer_set.candidates(asker, ORG, NS, declared)
        return names, await answer_set.readable(asker, ORG, names)

    return asyncio.run(run())


def test_an_unreadable_and_an_unknown_name_leave_the_same_set(gate: list[str]) -> None:
    sets = []
    for other in ("docs-restricted", "no-such-namespace"):
        names, readable = _resolved(["docs-public", other])
        sets.append(assemble(names, readable, audience=""))
    assert sets[0] == sets[1]
    assert sets[0].namespaces == (NS, "docs-public") and sets[0].unread_count == 1
    # The home namespace is authorized as an ask is, never again here.
    assert NS not in gate


def test_an_unverifiable_check_leaves_the_name_out_and_does_not_refuse(gate: list[str]) -> None:
    names, readable = _resolved(["docs-unverified", "docs-guides"])
    assert names == (NS, "docs-unverified", "docs-guides")
    assert readable == [NS, "docs-guides"]


def test_the_personal_alias_is_counted_once_beside_its_own_name(
    gate: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.auth.sharing import personal_name

    end_user = _caller(subject="user:dana")
    own = personal_name(ORG, end_user.subject)
    READS.add(own)
    try:
        names, readable = _resolved(["@me", own], end_user)
    finally:
        READS.discard(own)
    assert names == (NS, own) and readable == [NS, own]
    # A caller with no personal collection keeps the alias, which the gate leaves out.
    names, readable = _resolved(["@me"])
    assert names == (NS, "@me") and readable == [NS]


def test_more_names_than_the_limit_are_refused_with_the_count(gate: list[str]) -> None:
    assert settings.assistant_max_namespaces == 16
    with pytest.raises(ValidationError) as over:
        _resolved([f"ns-{i}" for i in range(16)])
    assert over.value.extra == {"reason": "namespaces_over_limit", "count": 17, "limit": 16}
    assert "17 namespaces" in over.value.message and gate == []


@pytest.fixture
def fleet(monkeypatch: pytest.MonkeyPatch) -> list[int]:
    """The live fleet's heartbeats, read through `machines.fleet_at`: every replica at
    the audience migration unless `fleet[0]` is 0, unreadable when it is -1. Returns
    the reads, after the state entry."""
    from server.core import instances

    state = [reach.AUDIENCE_MIGRATION]

    async def read_live(_ch: Any, **_: Any) -> list[dict[str, Any]]:
        state.append(state[0])
        if state[0] < 0:
            raise ConnectionError("heartbeats unreadable")
        return [{"schema_version": state[0]}]

    monkeypatch.setattr(instances, "read_live", read_live)
    monkeypatch.setattr(answer_set, "get_client", lambda: object())
    return state


@pytest.mark.parametrize("version", [0, -1])
def test_an_audience_waits_for_every_replica_to_read_it(fleet: list[int], version: int) -> None:
    fleet[0] = version
    with pytest.raises(OverloadedError) as refused:
        asyncio.run(answer_set.admit_audience(GROUP))
    assert refused.value.extra["reason"] == "rollout_incomplete"
    assert refused.value.extra["retry_after_s"] == 30


def test_no_audience_and_the_askers_own_read_no_fleet(fleet: list[int]) -> None:
    own = reach.Reach(
        org=ORG, person="alice", audience=reach.Audience("user", name="alice", sent="user:alice")
    )
    for unnarrowed in (None, reach.Reach(org=ORG), own):
        asyncio.run(answer_set.admit_audience(unnarrowed))
    assert fleet == [reach.AUDIENCE_MIGRATION], "no heartbeat was read"
    asyncio.run(answer_set.admit_audience(GROUP))
    assert len(fleet) == 2


def test_authorize_takes_no_audience_of_its_own() -> None:
    assert list(inspect.signature(runtime.authorize).parameters) == ["auth", "org", "namespace"]


def _groups(monkeypatch: pytest.MonkeyPatch) -> None:
    from server.auth import sharing

    async def groups_with_members(_org: str) -> set[str]:
        return {"group:g"}

    monkeypatch.setattr(sharing, "groups_with_members", groups_with_members)


@pytest.mark.parametrize("bound", ["header", "claim", "body"])
def test_the_chat_route_refuses_an_audience_until_every_replica_reads_it(
    client: Any,
    world: Any,
    native_model: list[str],
    fleet: list[int],
    monkeypatch: pytest.MonkeyPatch,
    bound: str,
) -> None:
    from unittest.mock import AsyncMock

    _groups(monkeypatch)
    fleet[0] = 0
    if bound == "claim":
        monkeypatch.setattr(
            routes,
            "verify_bearer_header",
            AsyncMock(side_effect=lambda *_a, **_k: _caller(aud_principal="group:g")),
        )
    http, rows = client
    headers = {**HEADERS, **({"X-Loom-Audience": "group:g"} if bound == "header" else {})}
    body: dict[str, Any] = {"messages": QUESTION}
    if bound == "body":
        body["loom"] = {"audience": "group:g"}
    r = http.post(ROUTE, headers=headers, json=body)
    assert r.status_code == 503, r.text
    detail = r.json()["detail"]
    assert (detail["code"], detail["reason"], detail["retry_after_s"]) == (
        "OVERLOADED",
        "rollout_incomplete",
        30,
    )
    assert native_model == [] and "minted" not in world.delegated
    assert [row["error_code"] for row in rows] == ["OVERLOADED"]


def test_the_chat_route_answers_for_the_audience_once_every_replica_reads_it(
    client: Any,
    world: Any,
    native_model: list[str],
    fleet: list[int],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _groups(monkeypatch)
    resolved: list[tuple[str, str]] = []
    real = reach.resolve

    async def resolve(auth: Any, org: str, **kw: Any) -> reach.Reach:
        resolved.append((kw["field"], kw["header"]))
        return await real(auth, org, **kw)

    monkeypatch.setattr(reach, "resolve", resolve)
    world.mirror_sources = [{"namespace": NS, "source_id": "source"}]
    http, _rows = client
    headers = {**HEADERS, "X-Loom-Audience": "Group:G"}
    r = http.post(ROUTE, headers=headers, json={"messages": QUESTION})
    assert r.status_code == 200, r.text
    assert resolved == [("", "Group:G")]
    body = r.json()
    assert (body["audience"], body["namespaces_read"], body["namespaces_unread_count"]) == (
        "group:g",
        [NS],
        0,
    )
    # The token carries the audience, and reads no mirror under it: none is admitted.
    assert world.minted.aud_principal == "group:g"
    assert world.delegated["answer_mirrors"] is False and world.source_queries == 0
    assert "mirrored" not in body


def test_ops_capabilities_reports_the_assistant_answers_under_an_audience() -> None:
    from server.insights.api.models_ops import OpsCapabilitiesInput
    from server.insights.app.ops import handle_ops_capabilities

    caps = asyncio.run(handle_ops_capabilities(OpsCapabilitiesInput()))
    assert caps.assistant_audience == "enforced"


def test_an_answer_token_from_a_consented_delegation_keeps_its_bot_consent_and_audience(
    grants: dict[tuple[str, str, str], Any],
) -> None:
    """A bot's delegation token asks for a person: the answer token reads for the same
    bot under the same consent, on the set the delegation carries, for the audience."""
    from server.auth.jwt import verify_token
    from server.operations.base import Role

    grants[("o", "docs-public", "alice")] = Role.VIEWER
    consent = "e" * 32
    parent = _login(
        namespaces=("a", "docs-public"),
        creator="alice",
        reads_as_creator=True,
        ceiling_bound=True,
        act="sa:helpdesk",
        delegation_id=consent,
        # The bot's token and the consent it was exchanged under.
        parents=(consent,),
        parent_subjects=("sa:helpdesk",),
        parent_iats=(int(time.time()),),
    )
    answer_reach = reach.Reach(
        org="o", mode="delegated", bot="sa:helpdesk", audience=GROUP.audience
    )
    names = ("a", "docs-public", "secret")
    token, sets = asyncio.run(
        runtime.answer_token(parent, "o", names, list(names), answer_reach=answer_reach)
    )
    answer = verify_token(token)
    assert (answer.act, answer.delegation_id) == ("sa:helpdesk", consent)
    assert answer.aud_principal == "group:g" and not answer.answer_mirrors
    assert set(answer.ns_roles) == {("a", "viewer"), ("docs-public", "viewer")}
    assert (sets.namespaces, sets.unread_count, sets.audience) == (
        ("a", "docs-public"),
        1,
        "group:g",
    )

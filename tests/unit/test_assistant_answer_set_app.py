"""The reads that decide an answer's set: the candidates its gate admits under the bound
reach (the request's names, or the home namespace's default answer set when it names
none), the audience's fleet gate, the chat route that binds the reach and records it on
its row, and the run's reads an answer records. A name the caller cannot read reads as
one that does not exist: counted, never named."""

from __future__ import annotations

import asyncio
import dataclasses
import inspect
import json
import time
from types import SimpleNamespace
from typing import Any

import pytest

from server.assistant.app import answer_set, ledger_facts, routes, runtime
from server.assistant.domain import outcomes
from server.assistant.domain.answer_set import AnswerSet, assemble
from server.auth import authz, reach
from server.auth.context import set_current_auth
from server.core import instances, request_work
from server.core.ch import sequential_reads_active
from server.core.errors import (
    AuthInsufficientError,
    BackendUnavailableError,
    OverloadedError,
    ValidationError,
)
from server.identity.app import answer_defaults
from server.knowledge.app.readable import readable_subset
from server.memory.app import run_reads
from server.settings import settings
from tests.unit._fleet import heartbeats
from tests.unit.test_assistant_authorization import HEADERS, NS, ORG, QUESTION, ROUTE, _caller
from tests.unit.test_assistant_authorization import client as client  # the fixture
from tests.unit.test_assistant_authorization import native_model as native_model  # the fixture
from tests.unit.test_assistant_authorization import world as world  # the fixture
from tests.unit.test_native_assistant_publication import _COMPLETION
from tests.unit.test_run_reads_record import _CH, _bot
from tests.unit.test_run_reads_record import store as store  # the fixture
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
        names = await answer_set.candidates(asker, ORG, NS, declared)
        return names, await readable_subset(ORG, NS, list(names[1:]), auth=asker)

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
        # Stripped first: ` @me ` resolves, and a name of spaces is dropped.
        names, readable = _resolved([" @me ", own, "  "], end_user)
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


def test_a_list_past_the_wires_bound_is_refused_as_over_the_limit_on_the_chat_route(
    client: Any, world: Any, native_model: list[str]
) -> None:
    """101 entries, though they repeat one name: refused before they are read, with the
    reason `assistant.ask` gives the same list."""
    http, rows = client
    loom = {"namespaces": ["docs-public"] * 101}
    r = http.post(ROUTE, headers=HEADERS, json={"messages": QUESTION, "loom": loom})
    assert r.status_code == 422, r.text
    detail = r.json()["detail"]
    assert (detail["reason"], detail["next_step"]) == (
        "namespaces_over_limit",
        "The request names too many namespaces.",
    )
    assert [row["error_code"] for row in rows] == ["VALIDATION_FAILED"] and native_model == []


@pytest.mark.parametrize("stream", [False, True])
def test_the_chat_route_names_each_loom_key_it_does_not_read(
    client: Any, world: Any, native_model: list[str], stream: bool
) -> None:
    """A misspelled option is served and named, as an op names an argument it does not
    read; the keys the route reads are not named."""
    http, _rows = client
    loom = {"namespace": ["docs-public"], "namespaces": [], "audience": "", "café": 1}
    body = {"messages": QUESTION, "loom": loom, "stream": stream}
    r = http.post(ROUTE, headers=HEADERS, json=body)
    assert r.status_code == 200, r.text
    assert r.headers["X-Loom-Ignored-Args"] == "loom.caf%C3%A9,loom.namespace"
    if not stream:
        assert r.json()["ignored_args"] == ["loom.café", "loom.namespace"]
    # Keys that cannot all be listed are refused before anything runs.
    loom = {f"{i:03}" + "k" * 60: 1 for i in range(40)}
    r = http.post(ROUTE, headers=HEADERS, json={"messages": QUESTION, "loom": loom})
    assert r.status_code == 422 and "too long to list" in r.json()["detail"]["message"]


def test_the_wires_bound_is_the_ceiling_of_the_namespace_limit() -> None:
    """The wire's bound on the list is the highest `assistant_max_namespaces` an operator
    may set, so neither changes without the other."""
    from server.assistant.api.models import AskOptions
    from server.settings import Settings

    [ceiling] = [
        m.le
        for m in Settings.model_fields["assistant_max_namespaces"].metadata
        if getattr(m, "le", None) is not None
    ]
    [wire, _none] = AskOptions.model_json_schema()["properties"]["namespaces"]["anyOf"]
    assert wire["maxItems"] == ceiling == 100


@pytest.fixture
def defaults(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """The stored default answer sets, by namespace; `defaults[NS] = None` makes the
    read fail, and an exception there is raised as it is. Each read is counted under the
    key `"reads"`, and whether the last one read with sequential consistency under
    `"sequential"`."""
    held: dict[str, Any] = {"reads": 0}

    async def stored(org: str, namespace: str) -> list[str]:
        assert org == ORG
        held["reads"] += 1
        held["sequential"] = sequential_reads_active()
        value = held.get(namespace, [])
        if value is None:
            raise ConnectionError("the registry could not be read")
        if isinstance(value, Exception):
            raise value
        return list(value)

    monkeypatch.setattr(answer_defaults, "stored", stored)
    return held


def test_a_request_that_names_no_namespaces_reads_the_default_set_within_reach(
    gate: list[str], defaults: dict[str, Any]
) -> None:
    defaults[NS] = ["docs-public", "docs-restricted", "@me"]
    names, readable = _resolved(None)
    # The default is the admin's names as stored; `@me` names no one's collection there.
    assert names == (NS, "docs-public", "docs-restricted", "@me")
    sets = assemble(names, readable, audience="")
    assert (sets.namespaces, sets.unread_count) == ((NS, "docs-public"), 2)
    assert defaults["reads"] == 1


def test_the_default_set_is_read_as_an_admin_last_wrote_it(
    gate: list[str], defaults: dict[str, Any]
) -> None:
    """Fails when an answer reads the default set without sequential consistency, so that
    a replica behind an admin's change still serves the members the admin removed."""
    defaults[NS] = ["docs-public"]
    assert _resolved(None)[0] == (NS, "docs-public")
    assert defaults["sequential"] is True


def test_a_request_that_names_a_set_never_reads_the_default(
    gate: list[str], defaults: dict[str, Any]
) -> None:
    defaults[NS] = ["docs-public"]
    assert _resolved([]) == ((NS,), [NS])
    assert _resolved(["docs-guides"]) == ((NS, "docs-guides"), [NS, "docs-guides"])
    assert defaults["reads"] == 0


def test_an_unread_default_refuses_and_never_reads_the_home_alone(
    gate: list[str], defaults: dict[str, Any]
) -> None:
    defaults[NS] = None
    with pytest.raises(BackendUnavailableError):
        _resolved(None)
    assert gate == []


def test_a_coded_refusal_of_the_default_read_keeps_its_own_wait(
    gate: list[str], defaults: dict[str, Any]
) -> None:
    defaults[NS] = OverloadedError("the registry is busy; retry", retry_after_s=7)
    with pytest.raises(OverloadedError) as refused:
        _resolved(None)
    assert refused.value.extra["retry_after_s"] == 7
    assert gate == []


def test_a_default_over_a_lowered_limit_refuses_with_its_own_reason(
    gate: list[str], defaults: dict[str, Any]
) -> None:
    assert settings.assistant_max_namespaces == 16
    sixteen_more = [f"ns-{i}" for i in range(16)]
    defaults[NS] = sixteen_more
    with pytest.raises(ValidationError) as over:
        _resolved(None)
    extra = over.value.extra
    assert extra == {"reason": "default_namespaces_over_limit", "count": 17, "limit": 16}
    detail = outcomes.annotated({"code": "VALIDATION_FAILED", **extra}, 422)
    assert (detail["outcome"], detail["category"], detail["retryable"]) == (
        "misconfigured",
        "configuration",
        False,
    )
    assert detail["next_step"] == (
        "This namespace's default answer set is longer than the limit of 16; an admin must "
        "shorten it."
    )
    # The same names declared are the request's to shorten.
    with pytest.raises(ValidationError) as named:
        _resolved(sixteen_more)
    assert named.value.extra["reason"] == "namespaces_over_limit"
    assert gate == []


def test_the_chat_route_reads_the_default_set_when_it_names_no_namespaces(
    client: Any, world: Any, native_model: list[str], gate: list[str]
) -> None:
    world.defaults[NS] = ["docs-public", "docs-restricted"]
    http, _rows = client
    r = http.post(ROUTE, headers=HEADERS, json={"messages": QUESTION})
    assert r.status_code == 200, r.text
    body = r.json()
    assert (body["namespaces_read"], body["namespaces_unread_count"]) == ([NS, "docs-public"], 1)
    assert set(world.delegated["requested"]) == {NS, "docs-public"}
    # An empty list sent reads the home namespace alone.
    r = http.post(ROUTE, headers=HEADERS, json={"messages": QUESTION, "loom": {"namespaces": []}})
    assert r.status_code == 200, r.text
    assert (r.json()["namespaces_read"], r.json()["namespaces_unread_count"]) == ([NS], 0)


@pytest.fixture
def fleet(monkeypatch: pytest.MonkeyPatch) -> list[int]:
    """The live fleet's heartbeats at the audience migration (`_fleet.heartbeats`), read
    through `instances.fleet_at_cached` when a reach is resolved."""
    monkeypatch.setattr(instances, "get_client", lambda: object())
    return heartbeats(monkeypatch, reach.AUDIENCE_MIGRATION)


def test_an_audience_waits_for_every_replica_to_read_it(fleet: list[int]) -> None:
    """The reach read the fleet when it was resolved (`Reach.recorded`): an answer reads
    no heartbeat of its own."""
    with pytest.raises(OverloadedError) as refused:
        answer_set.admit_audience(GROUP)
    assert refused.value.extra["reason"] == "rollout_incomplete"
    assert refused.value.extra["retry_after_s"] == 30
    answer_set.admit_audience(dataclasses.replace(GROUP, recorded=True))
    assert fleet == [reach.AUDIENCE_MIGRATION], "no heartbeat was read"


def test_no_audience_and_the_askers_own_wait_for_nothing() -> None:
    own = reach.Reach(
        org=ORG, person="alice", audience=reach.Audience("user", name="alice", sent="user:alice")
    )
    for unnarrowed in (None, reach.Reach(org=ORG), own):
        answer_set.admit_audience(unnarrowed)


def test_authorize_takes_no_audience_of_its_own() -> None:
    assert list(inspect.signature(runtime.authorize).parameters) == ["auth", "org", "namespace"]


def _groups(monkeypatch: pytest.MonkeyPatch) -> None:
    from server.auth import sharing

    async def groups_with_members(_org: str) -> set[str]:
        return {"group:g"}

    monkeypatch.setattr(sharing, "groups_with_members", groups_with_members)


@pytest.mark.parametrize(("bound", "version"), [("header", 0), ("claim", 0), ("body", -1)])
def test_the_chat_route_refuses_an_audience_until_every_replica_reads_it(
    client: Any,
    world: Any,
    native_model: list[str],
    fleet: list[int],
    monkeypatch: pytest.MonkeyPatch,
    bound: str,
    version: int,
) -> None:
    """A replica behind, or a fleet whose heartbeats cannot be read."""
    from unittest.mock import AsyncMock

    _groups(monkeypatch)
    fleet[0] = version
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
    # The ledger records an audience only once every replica does (`Reach.recorded`).
    assert rows[0]["turn"].audience == ""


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
    http, rows = client
    headers = {**HEADERS, "X-Loom-Audience": "Group:G"}
    r = http.post(ROUTE, headers=headers, json={"messages": QUESTION})
    assert r.status_code == 200, r.text
    assert resolved == [("", "Group:G")]
    # The row, written once the answer ended, records the audience as an op's row does.
    (row,) = rows
    assert (row["turn"].audience, row["turn"].bot) == ("group:g", "")
    body = r.json()
    assert (body["audience"], body["namespaces_read"], body["namespaces_unread_count"]) == (
        "group:g",
        [NS],
        0,
    )
    # The token carries the audience. The mirror admission runs over the readable names
    # as for an answer to the asker alone, so the answer is marked; its token reads no
    # mirror for a caller that declares no session protection.
    assert world.minted.aud_principal == "group:g"
    assert world.mirror_reads == [[NS]] and body["mirrored"] is True
    assert world.delegated["answer_mirrors"] is False


@pytest.mark.parametrize("protected", [False, True])
def test_an_answer_for_an_audience_admits_mirrors_as_one_for_the_asker(
    world: Any, protected: bool
) -> None:
    """Fails when an answer under a group audience skips the mirror admission, reads it
    over other names than the readable ones, or mints a token that reads mirrors for a
    caller that declares no session protection. Which copies the token reads under the
    audience is the read plan's call at each tool call, not the answer's."""
    from server.auth.session_protection import request_declaration

    world.mirror_sources = [{"namespace": NS, "source_id": "source"}]
    headers = [(b"x-loom-session-protection", b"v1")] if protected else []

    async def run() -> runtime.Ticket:
        request_work.begin()
        with request_declaration({"headers": headers}):
            ticket = await runtime.open_answer(
                _caller(), ORG, NS, answer_reach=dataclasses.replace(GROUP, recorded=True)
            )
        ticket.release()
        return ticket

    ticket = asyncio.run(run())
    assert world.mirror_reads == [[NS]]
    assert ticket.mirrored and world.minted.aud_principal == "group:g"
    assert ticket.reads_mirrors is world.delegated["answer_mirrors"] is protected
    assert runtime._running == {}


def test_an_unread_mirror_admission_refuses_an_answer_for_an_audience_marked(
    world: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a mirror admission that cannot be read lets an answer under an audience
    go on as an ordinary one, or refuses it unmarked."""
    from server.knowledge.app import source_access

    async def unread(*_: Any) -> bool:
        raise ConnectionError("the source registry is down")

    monkeypatch.setattr(source_access, "has_active_per_item_sources", unread)

    async def run() -> request_work.RequestWork:
        bag = request_work.begin()
        with pytest.raises(BackendUnavailableError) as refused:
            await runtime.open_answer(
                _caller(), ORG, NS, answer_reach=dataclasses.replace(GROUP, recorded=True)
            )
        assert "could not be checked" in refused.value.message
        return bag

    bag = asyncio.run(run())
    assert bag.mirror_marked
    assert "minted" not in world.delegated and runtime._running == {}


def test_assistant_ask_answers_for_the_audience_through_the_op_gate(
    world: Any,
    native_model: list[str],
    fleet: list[int],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The op gate binds a narrowed read scope for an audience (`gates.read_scope`): the
    ask is admitted on the asker's own token scope, and the answer reads for the group."""
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from server.auth.jwt import mint_token
    from server.core.errors import register_exception_handler
    from server.transport import http as http_mod

    async def group_reads(_org: str, _audience: reach.Audience) -> frozenset[str]:
        return frozenset({NS})

    _groups(monkeypatch)
    monkeypatch.setattr(reach, "_namespaces", group_reads)
    monkeypatch.setattr(http_mod, "_emit_event", lambda *_a, **_k: None)
    app = FastAPI()
    register_exception_handler(app)
    app.include_router(http_mod.build_router())
    token = mint_token(subject="alice", org=ORG, namespaces=[NS], roles=["viewer"])
    r = TestClient(app).post(
        "/v1/assistant.ask",
        headers={"Authorization": f"Bearer {token}", "X-Loom-Audience": "group:g"},
        json={"org": ORG, "namespace": NS, "question": "How many memories?"},
    )
    assert r.status_code == 200, r.text
    body = r.json()
    assert (body["audience"], body["namespaces_read"], body["namespaces_unread_count"]) == (
        "group:g",
        [NS],
        0,
    )
    assert world.minted.aud_principal == "group:g" and native_model == ["model", "stream"]


@pytest.mark.parametrize(
    ("claims", "admitted"),
    [({}, True), ({"read_scope": "own_user", "read_user_id": "dana"}, False)],
)
def test_an_ask_for_an_audience_is_judged_on_the_tokens_own_read_scope(
    world: Any, claims: dict[str, str], admitted: bool
) -> None:
    from server.core.errors import AuthInsufficientError
    from server.identity.domain.read_scope import ReadFilters, bind_request_read_filters

    asker = _caller(**claims)

    async def ask() -> None:
        with reach.bound(GROUP):
            # The scope the op gate binds for an audience (`gates._audience_read_scope`).
            bind_request_read_filters(asker, ReadFilters("own_user", "-", None))
            await runtime.authorize(asker, ORG, NS)

    if admitted:
        asyncio.run(ask())
        return
    with pytest.raises(AuthInsufficientError) as refused:
        asyncio.run(ask())
    assert refused.value.extra["reason"] == "narrowed"


def test_a_session_naming_every_namespace_holds_its_set_alone(
    world: Any, grants: dict[tuple[str, str, str], Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A `*` session's own claim admits `*` and every name: naming `*` reads no namespace
    more. The answer token holds viewer on exactly the set, and `*` is counted."""
    from unittest.mock import AsyncMock

    from server.auth import delegation
    from server.auth.jwt import verify_token
    from server.operations.base import Role

    async def admits(*_a: Any, **_kw: Any) -> None:
        return None

    monkeypatch.setattr(authz, "check_authorized", admits)
    monkeypatch.setattr(authz, "may_be_restricted", AsyncMock(return_value=False))
    monkeypatch.setattr(runtime, "delegate", delegation.delegate)
    for name in (NS, "docs-public"):
        grants[(ORG, name, "alice")] = Role.VIEWER
    session = _login(org=ORG, namespaces=("*",), roles=(Role.VIEWER,))

    async def opened() -> runtime.Ticket:
        set_current_auth(session)
        return await runtime.open_answer(session, ORG, NS, declared=["*", "docs-public"])

    ticket = asyncio.run(opened())
    ticket.release()
    assert ticket.answer_set == AnswerSet(NS, (NS, "docs-public"), 1)
    answer = verify_token(ticket.token)
    assert set(answer.ns_roles) == {(NS, "viewer"), ("docs-public", "viewer")}
    assert "*" not in answer.namespaces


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
    token, read = asyncio.run(
        runtime.answer_token(
            parent, "o", names, list(names), answer_reach=answer_reach, jti=runtime.answer_jti()
        )
    )
    answer = verify_token(token)
    assert (answer.act, answer.delegation_id) == ("sa:helpdesk", consent)
    assert answer.aud_principal == "group:g" and not answer.answer_mirrors
    assert set(answer.ns_roles) == {("a", "viewer"), ("docs-public", "viewer")}
    assert (read.namespaces, read.unread_count, read.audience) == (
        ("a", "docs-public"),
        1,
        "group:g",
    )


@pytest.mark.parametrize("carried", [(), ("a",)], ids=["nothing", "another"])
def test_a_home_the_delegation_cannot_carry_refuses_alike_whatever_else_it_carries(
    grants: dict[tuple[str, str, str], Any], carried: tuple[str, ...]
) -> None:
    """The creator holds no grant on the home namespace: the refusal is the same whether
    the delegation could carry another namespace of the set or nothing at all, so it
    tells the asker nothing of the others."""
    parent = _login(
        namespaces=("a", "secret"),
        creator="alice",
        reads_as_creator=True,
        ceiling_bound=True,
        parents=("p" * 32,),
        parent_subjects=("alice",),
        parent_iats=(int(time.time()),),
    )
    names = ("secret", *carried)
    with pytest.raises(AuthInsufficientError) as refused:
        asyncio.run(runtime.answer_token(parent, "o", names, list(names), jti=runtime.answer_jti()))
    assert refused.value.extra["reason"] == "no_read"
    assert refused.value.message == "the caller cannot read 'secret' in 'o'"


def test_an_answers_ledger_facts_count_its_set_and_name_only_its_audience_kind() -> None:
    read = AnswerSet(NS, (NS, "docs-public"), unread_count=2, audience="group:g")
    ticket = runtime.Ticket(
        ORG, NS, "t", 1, "viewer", read, reader_digest="reader", answer_reach=GROUP
    )
    facts = ledger_facts.facts(None, answer_set=read, audience=ticket.audience_kind)
    assert (facts["namespaces_read"], facts["namespaces_skipped"], facts["audience"]) == (
        "2",
        "2",
        "group",
    )
    assert "docs-public" not in json.dumps(facts) and "group:g" not in json.dumps(facts)
    # An audience that names the asker, or none, reads as the asker alone.
    own = reach.Reach(
        org=ORG, person="alice", audience=reach.Audience("user", name="alice", sent="user:alice")
    )
    for unnarrowed in (own, None):
        assert dataclasses.replace(ticket, answer_reach=unnarrowed).audience_kind == "self"


def test_a_refusal_after_the_reach_resolved_records_its_bot_and_audience(
    client: Any,
    world: Any,
    native_model: list[str],
    fleet: list[int],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A bot asks for a group over more namespaces than an answer reads: the refused
    row records the bot and the audience, as an op's refused row does."""
    from unittest.mock import AsyncMock

    _groups(monkeypatch)
    bot = _caller(subject="sa:helper", is_service_account=True)
    monkeypatch.setattr(
        routes, "verify_bearer_header", AsyncMock(side_effect=lambda *_a, **_k: bot)
    )
    http, rows = client
    loom = {"namespaces": [f"ns-{i}" for i in range(16)], "audience": "group:g"}
    r = http.post(ROUTE, headers=HEADERS, json={"messages": QUESTION, "loom": loom})
    assert r.status_code == 422, r.text
    assert r.json()["detail"]["reason"] == "namespaces_over_limit"
    (row,) = rows
    assert row["error_code"] == "VALIDATION_FAILED"
    assert (row["turn"].audience, row["turn"].bot) == ("group:g", "helper")
    assert native_model == []


def test_an_answer_records_each_namespace_of_its_set_as_its_runs_reads(
    store: _CH, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The answer's tool calls note what they serve in requests of their own: the reply
    records its whole set, so a write a bot makes of the answer is labelled from every
    namespace the answer may quote, not from its home namespace alone."""
    from server.assistant.api.models import AssistantAskInput
    from server.assistant.app import service
    from server.assistant.app.ask import handle_assistant_ask
    from server.operations.registry import OPERATIONS_BY_NAME

    read = AnswerSet("team", ("team", "docs-public"), unread_count=1)

    async def ask(*_: Any, **__: Any) -> runtime.Answer:
        return runtime.Answer(read, text=["an answer"], completion=_COMPLETION)

    monkeypatch.setattr(runtime, "ask", ask)
    monkeypatch.setattr(service, "current_definition", lambda: SimpleNamespace(model="m"))
    asker = _bot()
    inp = AssistantAskInput(
        org=asker.org, namespace="team", question="q", namespaces=["docs-public"]
    )

    async def run() -> None:
        set_current_auth(asker)
        with request_work.collect_served() as served:
            out = await handle_assistant_ask(inp)
        assert served.namespaces == {"team", "docs-public"}
        op = OPERATIONS_BY_NAME["assistant.ask"]
        rec = await run_reads.recording(op, asker, asker.org, inp, "team")
        assert rec is not None
        await run_reads.record_reply(rec, op, "team", served, out)

    asyncio.run(run())
    assert sorted(r["namespace"] for r in store.rows()) == ["docs-public", "team"]

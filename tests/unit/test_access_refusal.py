"""A code/tracker refusal says who, which index, how to get
in, and that retrying on another connection will not help."""

from __future__ import annotations

import json
from dataclasses import replace
from typing import Any
from unittest.mock import AsyncMock

import pytest

import server.transport.mcp_auth as mcp_auth
import server.transport.mcp_call as mcp_call
from server.auth import authz
from server.auth.authz import UNWIELDED_NOTE, ActedForRefused
from server.auth.jwt import AuthInfo
from server.core.naming import RESERVED_REFUSED
from server.operations.base import Role
from server.operations.registry import OPERATIONS_BY_NAME
from server.transport import access_refusal as ar
from server.transport.mcp_op import TOOLS_BY_NAME
from tests.unit.code_fixtures import repo_config
from tests.unit.principals import principal


def _person() -> AuthInfo:
    return principal(
        Role.WRITER, org="clickhouse", subject="avery@example.com", service_account=False
    )


def test_a_self_signup_token_is_told_to_claim_or_mint() -> None:
    machine = principal(
        Role.WRITER, org="clickhouse", subject="sa:agent-ubuntu-box-claude-c-2cfdb3"
    )
    body = ar.refusal(machine, "clickhouse", "code-loom", noted=False)
    assert body["code"] == "AUTH_INSUFFICIENT" and body["reason"] == "NO_REPO_ACCESS"
    assert body["retry"] is False and body["namespace"] == "code-loom"
    assert "clickhouse/code-loom" in body["error"] and "do not retry" in body["error"]
    assert "claim-*.txt" in body["error"] and "loom mint-token --save" in body["error"]


def test_a_person_is_told_to_request_the_grant() -> None:
    body = ar.refusal(_person(), "clickhouse", "code-loom", noted=False)
    assert "dashboard's Repositories page" in body["error"] and "claim" not in body["error"]


async def test_a_tracker_refusal_names_repositories_and_the_namespaces_page() -> None:
    auth = _person()
    by_op = (
        await mcp_call.forbidden_result(
            OPERATIONS_BY_NAME["tracker.item"],
            PermissionError("cannot access"),
            auth,
            "clickhouse",
            "tracker-loom",
        )
    )["structuredContent"]["error"]
    by_tool = mcp_auth._not_accessible_result(
        "loom_tracker_search", auth, "tracker-loom", org="clickhouse"
    )["structuredContent"]["error"]
    for text in (by_op, by_tool):
        assert "the dashboard's Repositories page" in text
        assert (
            "for a tracker namespace, search its exact name on the Namespaces in your org page"
            in text
        )


async def test_role_check_refusal_on_a_code_op_is_actionable() -> None:
    auth = principal(Role.WRITER, org="clickhouse", subject="sa:agent-x")
    out = await mcp_call.forbidden_result(
        OPERATIONS_BY_NAME["code.search"],
        PermissionError("cannot access"),
        auth,
        "clickhouse",
        "code-loom",
    )
    sc = out["structuredContent"]
    assert out["isError"] and (sc["code"], sc["reason"]) == ("AUTH_INSUFFICIENT", "NO_REPO_ACCESS")
    mem = await mcp_call.forbidden_result(
        OPERATIONS_BY_NAME["memory.get"], PermissionError("nope"), auth, "clickhouse", "jdoe"
    )
    assert mem["structuredContent"]["code"] == "AUTH_INSUFFICIENT"
    assert "reason" not in mem["structuredContent"]


def test_not_accessible_on_a_code_tool_is_actionable_memory_unchanged() -> None:
    auth = _person()
    code = mcp_auth._not_accessible_result("loom_code_grep", auth, "code-loom", org="clickhouse")
    assert code["structuredContent"]["reason"] == "NO_REPO_ACCESS"
    assert code["structuredContent"]["code"] == "AUTH_INSUFFICIENT"
    mem = mcp_auth._not_accessible_result("loom_memory_get", auth, "other", org="clickhouse")
    assert mem["structuredContent"]["code"] == "NAMESPACE_NOT_ACCESSIBLE"


def test_a_refused_collection_points_at_collection_list_and_a_namespace_does_not() -> None:
    auth = AuthInfo(
        subject="avery@example.com",
        org="clickhouse",
        namespaces=("n",),
        roles=(Role.WRITER,),
        is_service_account=False,
    )
    col = mcp_auth._not_accessible_result("loom_memory_get", auth, "col-research", org="clickhouse")
    assert "collection.list" in col["structuredContent"]["error"]
    assert "Find public namespaces to join" not in col["structuredContent"]["error"], (
        "a collection is never joined"
    )
    assert col["content"][0]["text"] == col["structuredContent"]["error"]
    other = mcp_auth._not_accessible_result("loom_memory_get", auth, "other", org="clickhouse")
    assert "collection.list" not in other["structuredContent"]["error"]
    assert mcp_auth.DASHBOARD_REQUEST in other["structuredContent"]["error"]


def test_a_connection_without_a_router_is_pointed_at_no_tool_it_cannot_call() -> None:
    auth = AuthInfo(
        subject="avery@example.com",
        org="clickhouse",
        namespaces=("n",),
        roles=(Role.WRITER,),
        is_service_account=False,
    )
    col = mcp_auth._not_accessible_result(
        "loom_knowledge_search", auth, "col-research", org="clickhouse", no_router=True
    )
    text = col["structuredContent"]["error"]
    assert "admin" in text
    assert "loom_op" not in text and "loom_search" not in text
    plain = mcp_auth._not_accessible_result(
        "loom_knowledge_search", auth, "other", org="clickhouse", no_router=True
    )
    assert mcp_auth.DASHBOARD_REQUEST in plain["structuredContent"]["error"]
    assert "loom_search" not in plain["structuredContent"]["error"]


def test_someone_elses_personal_collection_gets_no_advice() -> None:
    auth = AuthInfo(
        subject="avery@example.com",
        org="clickhouse",
        namespaces=("n",),
        roles=(Role.WRITER,),
        is_service_account=False,
    )
    personal = mcp_auth._not_accessible_result(
        "loom_memory_get", auth, "col-me-0123456789abcdef", org="clickhouse"
    )
    text = personal["structuredContent"]["error"]
    # A personal collection takes no grant, so the refusal names none.
    assert (
        "grant" not in text
        and "Find public namespaces to join" not in text
        and "collection.list" not in text
    )


def test_a_scoped_token_refused_a_collection_is_told_its_claim_must_name_it() -> None:
    def scoped(ns_roles: tuple[tuple[str, str], ...]) -> AuthInfo:
        return AuthInfo(
            subject="avery@example.com",
            org="clickhouse",
            namespaces=("n",),
            roles=(Role.WRITER,),
            is_service_account=False,
            ns_roles=ns_roles,
        )

    # Both needs, read from the token alone: a claim that names it, and the grant a new
    # token is capped to.
    capped = mcp_auth._not_accessible_result(
        "loom_memory_get", scoped((("n", "writer"),)), "col-research", org="clickhouse"
    )
    text = capped["structuredContent"]["error"]
    assert text == (
        "collection 'col-research' is not in your accessible list: this token's claim must name"
        " it, and 'avery@example.com' must hold a grant of at least viewer on it or a collection"
        " above it (directly, through a group or to everyone)."
    )
    # Its claim already names the collection: the grant is what is missing.
    named = mcp_auth._not_accessible_result(
        "loom_memory_get", scoped((("col-research", "viewer"),)), "col-research", org="clickhouse"
    )
    assert "claim must" not in named["structuredContent"]["error"]
    assert "grant on it" in named["structuredContent"]["error"]
    # Refused in another org: a claim names a collection in its token's org only.
    away = mcp_auth._not_accessible_result(
        "loom_memory_get", scoped((("col-research", "viewer"),)), "col-research", org="elsewhere"
    )
    assert "this token's claim must name it" in away["structuredContent"]["error"]


def test_a_delegated_token_refused_a_collection_is_told_its_creator_needs_a_grant() -> None:
    bot = AuthInfo(
        subject="sa:bot",
        org="clickhouse",
        namespaces=("col-research",),
        roles=(Role.WRITER,),
        is_service_account=True,
        creator="alice",
    )
    text = mcp_auth._not_accessible_result(
        "loom_memory_get", bot, "col-research", org="clickhouse"
    )["structuredContent"]["error"]
    assert "This token's creator must be active and hold a grant on it too." in text
    assert "must mint" not in text


def test_an_unverified_collection_refusal_asks_for_no_grant() -> None:
    """The check itself failed: the agent may hold a grant, so it is not sent to ask."""
    auth = AuthInfo(
        subject="avery@example.com",
        org="clickhouse",
        namespaces=("n",),
        roles=(Role.WRITER,),
        is_service_account=False,
    )
    text = mcp_auth._not_accessible_result(
        "loom_memory_get", auth, "col-research", org="clickhouse", unverified=True
    )["structuredContent"]["error"]
    assert text == "collection 'col-research' is not in your accessible list."


def test_a_claim_capped_delegated_token_is_told_its_creator_needs_a_grant_too() -> None:
    """The MCP screen says what the gate says: the claim, the grant and the creator's."""
    bot = AuthInfo(
        subject="sa:bot",
        org="clickhouse",
        namespaces=("*",),
        roles=(Role.WRITER,),
        is_service_account=True,
        creator="alice",
    )
    text = mcp_auth._not_accessible_result(
        "loom_memory_get", bot, "col-research", org="clickhouse"
    )["structuredContent"]["error"]
    assert "this token's claim must name it" in text
    assert text.endswith("This token's creator must be active and hold a grant on it too.")


def test_a_collection_refusal_never_says_to_omit_the_namespace() -> None:
    """A write meant for the collection would land in the default namespace instead."""
    auth = AuthInfo(
        subject="avery@example.com",
        org="clickhouse",
        namespaces=("n",),
        roles=(Role.WRITER,),
        is_service_account=False,
    )
    text = mcp_auth._not_accessible_result("loom_op", auth, "col-handbook", org="clickhouse")[
        "structuredContent"
    ]["error"]
    assert "Omit the namespace" not in text
    assert "collection.list (through loom_op)" in text
    plain = mcp_auth._not_accessible_result("loom_op", auth, "team-x", org="clickhouse")[
        "structuredContent"
    ]["error"]
    assert "Omit the namespace argument" in plain


def test_a_collection_refusal_names_a_collection_never_a_namespace() -> None:
    auth = AuthInfo(
        subject="avery@example.com",
        org="clickhouse",
        namespaces=("n",),
        roles=(Role.WRITER,),
        is_service_account=False,
    )
    for tool in ("loom_op", "loom_memory_get"):
        for name in ("col-handbook", "col-me-0123456789abcdef"):
            text = mcp_auth._not_accessible_result(tool, auth, name, org="clickhouse")[
                "structuredContent"
            ]["error"]
            assert text.startswith(f"collection {name!r} is not in your accessible list")
            assert "namespace 'col-" not in text
    plain = mcp_auth._not_accessible_result("loom_op", auth, "team-x", org="clickhouse")[
        "structuredContent"
    ]["error"]
    assert plain.startswith("namespace 'team-x' is not in your accessible list")


def _third_party_session(**fields: object) -> AuthInfo:
    """A platform admin's session in a third-party client: the role counts as writer."""
    return principal(
        Role.PLATFORM_ADMIN,
        org="clickhouse",
        namespaces=("personal",),
        service_account=False,
        session_id="family-1",
        **fields,
    )


async def test_an_index_refusal_says_why_a_held_platform_admin_does_not_count() -> None:
    """The index refusal replaces the gate's message, so it carries the note itself:
    `/v1/whoami` lists the role as minted. The note reads the token alone, so the gate's
    refusal and the namespace screen's, which also refuses a name that does not exist,
    say the same."""
    session = _third_party_session()
    writer = replace(session, roles=(Role.WRITER,))
    for op, tool, ns in (
        ("code.search", "loom_code_grep", "code-loom"),
        ("tracker.item", "loom_tracker_search", "tracker-loom"),
    ):
        for auth, noted in ((session, True), (writer, False)):
            by_op = (
                await mcp_call.forbidden_result(
                    OPERATIONS_BY_NAME[op], PermissionError("refused"), auth, "clickhouse", ns
                )
            )["structuredContent"]["error"]
            by_tool = mcp_auth._not_accessible_result(tool, auth, ns, org="clickhouse")[
                "structuredContent"
            ]["error"]
            assert by_op == by_tool
            assert by_op.count(UNWIELDED_NOTE) == int(noted), by_op
            assert by_op.endswith(f". {UNWIELDED_NOTE}") is noted, by_op


def test_a_namespace_or_collection_refusal_says_why_a_held_platform_admin_does_not_count() -> None:
    """The namespace screen gets a yes or no from the gate, not its message, so its own
    refusal carries the note, read from the token alone: the same answer for a namespace or
    collection that does not exist, whether or not the check ran, on every connection."""
    session = _third_party_session()
    # A scoped token's claim caps it on a collection its claim does not name.
    scoped = _third_party_session(ns_roles=(("personal", "admin"),))
    for holder in (session, scoped):
        writer = replace(holder, roles=(Role.WRITER,))
        for ns in ("team-x", "col-team-docs", "col-me-0123456789abcdef"):
            for auth, noted in ((holder, True), (writer, False)):
                for flags in ({}, {"unverified": True}, {"no_router": True}, {"away": True}):
                    text = mcp_auth._not_accessible_result(
                        "loom_memory_get", auth, ns, org="clickhouse", **flags
                    )["structuredContent"]["error"]
                    assert text.count(UNWIELDED_NOTE) == int(noted), (ns, flags, text)
                    assert text.endswith(f". {UNWIELDED_NOTE}") is noted, (ns, flags, text)


async def test_a_refused_subject_or_a_reserved_name_gets_no_note(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Neither turns on the role. A refused subject is answered as HTTP answers it, the
    gate's role refusal with the refused subject's reason and no index reason, by the
    namespace screen too; a mirror's or code store's name refuses every token."""
    session = _third_party_session()
    refused = ActedForRefused("the subject this request acts for is revoked or deprovisioned")
    by_op = (
        await mcp_call.forbidden_result(
            OPERATIONS_BY_NAME["code.search"], refused, session, "clickhouse", "code-loom"
        )
    )["structuredContent"]
    assert (by_op["code"], by_op["reason"]) == ("AUTH_INSUFFICIENT", "subject_refused")
    assert UNWIELDED_NOTE not in by_op["error"]

    async def refuse_subject(*_a: Any, **_k: Any) -> None:
        raise refused

    monkeypatch.setattr(authz, "check_authorized", refuse_subject)
    ledgered: list[str] = []
    monkeypatch.setattr(
        mcp_auth, "_ledger_refusal", lambda *_a, **k: ledgered.append(k.get("org", ""))
    )
    for tool, ns in (("loom_memory_get", "team-x"), ("loom_code_grep", "code-loom")):
        call = {"id": 1, "params": {"name": tool, "arguments": {"namespace": ns}}}
        screened = await mcp_auth._screen_tool_call(call, session)
        assert screened is not None
        # The op gate's answer, in one shape on MCP.
        gate = await mcp_call.forbidden_result(
            TOOLS_BY_NAME[tool], refused, session, "clickhouse", ns
        )
        assert screened["result"] == gate
        assert gate["structuredContent"]["error"].endswith(str(refused))
    # Recorded in the org the call acts in, which an org-wide token acting for a subject
    # names.
    args = {"org": "acme", "namespace": "team-x"}
    call = {"id": 1, "params": {"name": "loom_memory_get", "arguments": args}}
    acting = replace(session, org="*", impersonated_by="sa:gateway")
    assert await mcp_auth._screen_tool_call(call, acting) is not None
    assert ledgered == ["clickhouse", "clickhouse", "acme"]
    # A tool that is no op has no op to name: the gate's words alone.
    call = {"id": 1, "params": {"name": "loom_activate", "arguments": {"namespace": "team-x"}}}
    screened = await mcp_auth._screen_tool_call(call, session)
    assert screened is not None
    said = {"error": str(refused), "code": "AUTH_INSUFFICIENT", "reason": "subject_refused"}
    assert screened["result"]["structuredContent"] == said

    reserved = "acl-" + "0" * 24
    screen = mcp_auth._not_accessible_result("loom_memory_get", session, reserved, org="clickhouse")
    assert UNWIELDED_NOTE not in screen["structuredContent"]["error"]
    assert not authz.wielding_admits(session, Role.VIEWER, "clickhouse", reserved)


@pytest.fixture(params=["registry unread", "registry read"])
def code_registry(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> str:
    """Before the code registry's first read the screen refuses a code tool's name as
    given; after it, the screen first resolves the name against the configured
    repositories (`mcp_auth._plane_namespace`)."""
    import server.tracker.domain.namespaces as tracker_ns
    from server.code.domain.index import repos
    from server.identity.app import namespace_classification

    if request.param == "registry read":
        loom = repo_config(org="clickhouse", namespace="code-loom", repo="clickhouse/loom")
        monkeypatch.setattr(repos, "registry_unread", lambda: False)
        monkeypatch.setattr(repos, "configured_repos", lambda: [loom])
        monkeypatch.setattr(tracker_ns, "configured_namespaces", list)
        # The snapshot the gate's read would note: no row's rule is closed.
        monkeypatch.setattr(namespace_classification, "_closed", {"clickhouse": frozenset()})
    else:
        monkeypatch.setattr(repos, "registry_unread", lambda: True)
    state: str = request.param
    return state


async def _screened(tool: str, namespace: str, auth: AuthInfo) -> dict[str, Any]:
    """The MCP namespace screen's answer to `tool` called on `namespace`."""
    args = {"org": "clickhouse", "namespace": namespace}
    call = {"id": 1, "params": {"name": tool, "arguments": args}}
    out = await mcp_auth._screen_tool_call(call, auth)
    assert out is not None, "the call was dispatched"
    result: dict[str, Any] = out["result"]
    return result


@pytest.mark.parametrize("name", ["crs-0123456789abcdef01234567", "acl-89abcdef0123456789abcdef"])
async def test_a_reserved_name_is_refused_with_its_reason_and_no_way_in(
    name: str, code_registry: str
) -> None:
    """No grant, join or other spelling admits a mirror's or a code store's name, so its
    MCP refusal offers none: the text is the gate's reason, which HTTP answers with, in the
    shape the tool's refusal has for any other name."""
    auth = _person()
    with pytest.raises(PermissionError) as gate:
        await authz.check_authorized(auth, Role.VIEWER, org="clickhouse", namespace=name)
    reason = str(gate.value)
    assert reason == RESERVED_REFUSED

    memory = await _screened("loom_memory_get", name, auth)
    assert memory["isError"] and memory["content"][0]["text"] == reason
    assert memory["structuredContent"] == {
        "error": reason,
        "code": "NAMESPACE_NOT_ACCESSIBLE",
        "namespace": name,
    }
    index = {"error": reason, "code": "AUTH_INSUFFICIENT", **ar.reason_fields(name)}
    for tool in ("loom_code_grep", "loom_tracker_search"):
        assert (await _screened(tool, name, auth))["structuredContent"] == index, tool
    # A code call addressed by the connection's code scope reaches the op gate instead.
    by_op = await mcp_call.forbidden_result(
        OPERATIONS_BY_NAME["code.search"], gate.value, auth, "clickhouse", name
    )
    assert by_op["structuredContent"] == index
    assert "grant" not in reason and "dashboard" not in reason


async def test_an_ordinary_name_the_token_cannot_read_keeps_its_way_in(
    code_registry: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Only the reserved forms lose the advice: a name a grant could admit, or that names
    no repository, is answered as before."""
    auth = _person()
    monkeypatch.setattr(mcp_auth, "_may_read", AsyncMock(return_value=(False, False)))
    memory = (await _screened("loom_memory_get", "team-x", auth))["structuredContent"]
    assert memory["code"] == "NAMESPACE_NOT_ACCESSIBLE"
    assert memory["next"] == mcp_auth.NAMESPACE_NEXT
    assert memory["error"].startswith("namespace 'team-x' is not in your accessible list")
    assert "Omit the namespace argument" in memory["error"]
    assert mcp_auth.DASHBOARD_REQUEST in memory["error"]
    code = (await _screened("loom_code_grep", "code-nope", auth))["structuredContent"]
    if code_registry == "registry read":
        assert code["abstain_code"] == "repo_not_indexed"
        assert "`code-nope`" in code["source_note"]
    else:
        assert code == ar.refusal(auth, "clickhouse", "code-nope", noted=False)
        assert "dashboard's Repositories page" in code["error"]


async def test_an_ops_own_step_in_place_of_the_screens_leaves_one_period(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the screen's refusal of a namespace for `assistant.ask`, whose own step
    stands in for the screen's, keeps the period that ended the screen's step: the text
    would read `list.. Omit`."""
    from server.transport import mcp

    monkeypatch.setattr(mcp_auth, "_may_read", AsyncMock(return_value=(False, False)))
    args = {"org": "clickhouse", "namespace": "team-x", "question": "q"}
    params = {"name": "loom_assistant_ask", "arguments": args}
    call = {"id": 1, "method": "tools/call", "params": params}
    out = await mcp._screened(call, _person(), None)
    assert out is not None, "the call was dispatched"
    text = out["result"]["content"][0]["text"]
    assert mcp_auth.NAMESPACE_NEXT not in text
    assert "accessible list. Omit the namespace argument" in text and ".." not in text


@pytest.fixture
def callers(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """`code.search`, `memory.search` and `ops.capabilities` on both transports for three
    tokens: two of one bot with admin on `code-loom`, `granter`, which is grants-only, and
    `plain`, which a stand-in for the role gate refuses in the words it gives a namespace
    that does not exist (`authz._unnamed_message`); and `end_user`, an end user's token,
    pinned to its own rows."""
    import asyncio

    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    import server.auth.bearer as bearer_mod
    import server.code.app.member_writes as member_writes
    import server.transport.mcp_outcome as mcp_outcome
    from server.auth.bot_flags import BotFlags
    from server.settings import settings
    from server.transport import http as http_mod

    def bot(flags: BotFlags) -> AuthInfo:
        return AuthInfo(
            subject="sa:triage",
            org="clickhouse",
            namespaces=("code-loom",),
            roles=(),
            ns_roles=(("code-loom", "admin"),),
            is_service_account=True,
            bot_flags=flags,
        )

    end_user = AuthInfo(
        subject="user:u1",
        org="clickhouse",
        namespaces=(),
        roles=(Role.VIEWER,),
        is_service_account=False,
        impersonated_by="gateway",
        read_scope="own_user",
        read_user_id="u1",
    )
    tokens = {
        "granter": bot(BotFlags(grants_only=True)),
        "plain": bot(BotFlags()),
        "end_user": end_user,
    }
    ledger: list[dict[str, Any]] = []
    reached: list[str] = []

    async def missing(auth: Any, op: Any, *, org: Any, namespace: Any, **_k: Any) -> None:
        reached.append("granter" if auth.bot_flags.grants_only else "plain")
        raise PermissionError(authz._unnamed_message(auth, op.required_role, org, namespace))

    async def _noop(*_a: Any, **_k: Any) -> None:
        return None

    def verified(token: str) -> AuthInfo:
        return tokens[token]

    ops = [OPERATIONS_BY_NAME[n] for n in ("code.search", "memory.search", "ops.capabilities")]
    monkeypatch.setattr(member_writes, "authorize_op", missing)
    monkeypatch.setattr("server.transport.gates.admitted", _noop)
    monkeypatch.setattr("server.auth.personal_namespace.ensure_personal_namespace_cached", _noop)
    monkeypatch.setattr(settings, "auth_required", True)
    monkeypatch.setattr(type(settings), "auth_actually_required", lambda self: True)
    monkeypatch.setattr(http_mod, "ALL_OPERATIONS", ops)
    monkeypatch.setattr(bearer_mod, "authenticate_token", AsyncMock(side_effect=verified))
    monkeypatch.setattr(http_mod, "_emit_event", lambda *a, **k: ledger.append(k))

    async def _no_defaults(auth: Any, client_name: str | None = None) -> None:
        return None

    monkeypatch.setattr(mcp_call, "_caller_defaults", _no_defaults)
    for mod in (mcp_call, mcp_outcome):
        monkeypatch.setattr(mod, "_emit_mcp_event", lambda *a, **k: ledger.append(k))
    app = FastAPI()
    app.include_router(http_mod.build_router())
    client = TestClient(app)

    def over_http(who: str, op: str, body: dict[str, Any]) -> Any:
        return client.post(f"/v1/{op}", json=body, headers={"Authorization": f"Bearer {who}"})

    def over_mcp(who: str, tool: str, body: dict[str, Any]) -> dict[str, Any]:
        """The answer a `/mcp` connection gives: the namespace screen, then the call."""
        params = {"name": tool, "arguments": dict(body)}
        call = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": params}
        screened = asyncio.run(mcp_auth._screen_tool_call(call, tokens[who]))
        out = screened or asyncio.run(mcp_call._call_tool(1, params, auth=tokens[who]))
        return dict(out["result"])

    return {"http": over_http, "mcp": over_mcp, "ledger": ledger, "reached": reached}


@pytest.mark.parametrize(
    ("op", "tool", "body"),
    [
        (
            "code.search",
            "loom_code_search",
            {"org": "clickhouse", "namespace": "code-loom", "query": "q"},
        ),
        (
            "memory.search",
            "loom_memory_search",
            {"org": "clickhouse", "namespace": "code-loom", "query": "q"},
        ),
    ],
)
def test_a_grants_only_bots_read_is_answered_as_a_namespace_that_does_not_exist(
    callers: dict[str, Any], op: str, tool: str, body: dict[str, Any]
) -> None:
    """Fails when a transport tells a grants-only bot's content read apart from the gate's
    refusal of a namespace that does not exist: over HTTP its body carries a reason, a
    join hint or a next step the gate's refusal in those words does not; over MCP, screen
    and call, it answers a namespace it holds otherwise than a missing one. That the words
    are the real gate's for a missing name is checked against a server
    (tests/integration/test_bot_flags.py)."""
    granter = callers["http"]("granter", op, body)
    plain = callers["http"]("plain", op, body)
    assert granter.status_code == plain.status_code == 403
    assert granter.json() == plain.json()
    assert granter.json()["detail"].get("reason") != "grants_only"
    held, missing = (
        json.dumps(callers["mcp"]("granter", tool, {**body, "namespace": ns})).replace(ns, "<ns>")
        for ns in ("code-loom", "code-gone")
    )
    assert held == missing and '"isError": true' in held
    # The grants-only bot is refused before the role gate reads anything for it.
    assert set(callers["reached"]) == {"plain"}


def test_a_grants_only_bots_read_tells_nothing_of_the_audience_it_names(
    callers: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a grants-only bot's audience is looked up before the gate refuses its
    read: a group with no member, or one whose members cannot be read, then answers 422
    `audience_unresolved` where a group with a member answers the gate's 403: the bot
    learns whether a group has a member, which no op it may call reads."""
    from server.auth import reach, sharing

    groups: dict[str, Any] = {
        "a member": frozenset({"group:g1"}),
        "no member": frozenset(),
        "unreadable members": RuntimeError("the group store cannot be read"),
    }
    looked_up: list[str] = []
    state: dict[str, Any] = {}

    async def _groups(org: str) -> frozenset[str]:
        looked_up.append(org)
        if isinstance(state["groups"], Exception):
            raise state["groups"]
        return frozenset(state["groups"])

    monkeypatch.setattr(sharing, "groups_with_members", _groups)
    monkeypatch.setattr(reach, "state", AsyncMock(return_value="enforced"))
    body = {"org": "clickhouse", "namespace": "code-loom", "query": "q", "audience": "group:g1"}
    answers = {}
    for name, held in groups.items():
        state["groups"] = held
        http = callers["http"]("granter", "code.search", body)
        mcp = callers["mcp"]("granter", "loom_code_search", body)
        answers[name] = (http.status_code, http.json(), mcp)
    assert answers["a member"] == answers["no member"] == answers["unreadable members"]
    status, _, mcp = answers["a member"]
    assert (status, mcp["structuredContent"]["code"]) == (403, "AUTH_INSUFFICIENT")
    assert looked_up == []
    assert set(callers["reached"]) == set()


@pytest.mark.parametrize("audience", ["group:g1", "user:x@corp.example"])
def test_an_end_user_tokens_read_tells_nothing_of_the_audience_it_names(
    callers: dict[str, Any], monkeypatch: pytest.MonkeyPatch, audience: str
) -> None:
    """Fails when an end-user token's audience is looked up before its read is refused:
    every audience narrows a token that reads as no person, and the read scope refuses a
    narrowed read of a token pinned to one user `audience_user_rows`, so a group with no
    member, or a person who does not exist, answered 422 `audience_unresolved` where the
    others answered 403."""
    from server.auth import aliases, reach, sharing

    looked_up: list[str] = []
    state: dict[str, Any] = {}

    async def _groups(org: str) -> frozenset[str]:
        looked_up.append("group")
        if isinstance(state["named"], Exception):
            raise state["named"]
        return frozenset({"group:g1"}) if state["named"] else frozenset()

    async def _owner(org: str, name: str) -> str | None:
        looked_up.append("person")
        if isinstance(state["named"], Exception):
            raise state["named"]
        return "x" if state["named"] else None

    monkeypatch.setattr(sharing, "groups_with_members", _groups)
    monkeypatch.setattr(aliases, "verified_owner", _owner)
    monkeypatch.setattr(reach, "state", AsyncMock(return_value="enforced"))
    # The MCP namespace screen lets the call through, so it reaches the audience.
    monkeypatch.setattr(mcp_auth, "_may_read", AsyncMock(return_value=(True, False)))
    body = {"org": "clickhouse", "namespace": "code-loom", "query": "q", "audience": audience}
    answers = {}
    for named in (True, False, RuntimeError("the directory cannot be read")):
        state["named"] = named
        http = callers["http"]("end_user", "code.search", body)
        mcp = callers["mcp"]("end_user", "loom_code_search", body)
        answers[repr(named)] = (http.status_code, http.json(), mcp)
    assert len({json.dumps(a, sort_keys=True) for a in answers.values()}) == 1, answers
    status, said, mcp = answers["True"]
    assert (status, said["detail"]["reason"]) == (403, "audience_user_rows")
    assert mcp["structuredContent"]["reason"] == "audience_user_rows"
    assert looked_up == []


def test_a_read_of_one_users_rows_under_an_audience_says_why_on_both_transports(
    callers: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a transport drops the reason of the read scope's refusal: a read that
    names an audience and a `user_id` is refused 403 `audience_user_rows`
    (`gates.read_scope`)."""
    import server.code.app.member_writes as member_writes
    from server.auth import reach, sharing

    async def _admitted(*_a: Any, **_k: Any) -> None:
        return None

    async def _groups(org: str) -> frozenset[str]:
        return frozenset({"group:g1"})

    # The role gate admits the bot, so the call reaches the read scope.
    monkeypatch.setattr(member_writes, "authorize_op", _admitted)
    monkeypatch.setattr(sharing, "groups_with_members", _groups)
    monkeypatch.setattr(reach, "state", AsyncMock(return_value="enforced"))
    monkeypatch.setattr(mcp_auth, "_may_read", AsyncMock(return_value=(True, False)))
    body = {
        "org": "clickhouse",
        "namespace": "code-loom",
        "query": "q",
        "audience": "group:g1",
        "user_id": "u1",
    }
    http = callers["http"]("plain", "code.search", body)
    mcp = callers["mcp"]("plain", "loom_code_search", body)["structuredContent"]
    said = http.json()["detail"]
    assert (http.status_code, said["reason"]) == (403, "audience_user_rows"), http.text
    assert (mcp["code"], mcp.get("reason")) == (said["code"], "audience_user_rows"), mcp
    assert said["message"] == mcp["message"]


def test_a_read_scope_that_names_no_user_is_refused_400_over_http(
    callers: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when HTTP answers a read scope that does not resolve otherwise than 400
    `IDENTITY_INCOMPLETE` in the refusal's own words (`gates.read_scope`), leaves the
    refusal off the ledger, or runs the handler: a token bound to its own user's rows
    that names no user, on a call that names none either."""
    import server.auth.bearer as bearer_mod
    import server.code.app.member_writes as member_writes
    from server.core.errors import IdentityIncompleteError
    from server.identity.domain.read_scope import resolve_read_filters

    unpinned = replace(_person(), read_scope="own_user")
    with pytest.raises(IdentityIncompleteError) as refusal:
        # The scope `memory.search` asks for when its body names none.
        resolve_read_filters(requested="namespace", user_id=None, session_id=None, auth=unpinned)
    monkeypatch.setattr(bearer_mod, "authenticate_token", AsyncMock(return_value=unpinned))
    # The role gate admits the token, so the call reaches the read scope.
    admits, handled = AsyncMock(return_value=None), AsyncMock()
    monkeypatch.setattr(member_writes, "authorize_op", admits)
    monkeypatch.setattr("server.transport.gates.handled", handled)
    body = {"org": "clickhouse", "namespace": "code-loom", "query": "q"}
    r = callers["http"]("unpinned", "memory.search", body)
    assert r.status_code == 400, r.text
    assert r.json()["detail"] == {"code": "IDENTITY_INCOMPLETE", "message": str(refusal.value)}
    assert [row["error_code"] for row in callers["ledger"]] == ["IDENTITY_INCOMPLETE"]
    admits.assert_awaited_once()
    handled.assert_not_awaited()


def test_a_grants_only_bots_other_op_is_refused_with_its_reason(callers: dict[str, Any]) -> None:
    r = callers["http"]("granter", "ops.capabilities", {})
    assert r.status_code == 403
    assert r.json()["detail"] == {
        "code": "AUTH_INSUFFICIENT",
        "message": "ops.capabilities is not open to a grants-only bot",
        "reason": "grants_only",
    }
    said = callers["mcp"]("granter", "loom_ops_capabilities", {})["structuredContent"]
    assert (said["code"], said["reason"]) == ("AUTH_INSUFFICIENT", "grants_only")
    assert callers["reached"] == []

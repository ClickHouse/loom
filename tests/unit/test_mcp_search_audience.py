"""An unaddressed `loom_search` over MCP under an audience is addressed to a namespace
the audience reads and reads only what the audience reads. The defaults fill in the
caller's own namespace, which a group audience never reads, so MCP addresses the search
again once the call's reach is bound; and MCP resolves the caller's fan-out to address
the search before it binds that reach, so the search's plan and memory leg must not
reuse that fan-out under the audience. A `loom_fetch` of items that names no namespace
is addressed to one of its items' namespaces likewise. `loom.read.audience` counts a call
over MCP as it counts the same call over HTTP: `served` only once its reply was built or
replayed."""

from __future__ import annotations

import asyncio
import copy
from collections.abc import Callable
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest

import server.auth.context as ctx
from server.auth import aliases, authz, reach, sharing
from server.auth.jwt import AuthInfo
from server.core.errors import BackendUnavailableError, LoomServerError, WrongCellError
from server.core.grant_cache import GrantMap
from server.core.naming import RESERVED_REFUSED
from server.core.read_envelope import Coverage
from server.operations.base import Role
from server.settings import settings
from tests.unit._search_plan import answered

ORG = "acme"
# The caller's own namespace, which the defaults fill in, and two collections it reads.
HOME, SHARED, CALLERS_ONLY = "alice", "col-support", "col-finance"
# A collection a platform admin reads through its role alone.
ROLE_ONLY = "col-board"
# What each audience reads: a group reads collections alone, a person ordinary
# namespaces too, and `group:r` reads nothing the caller reads.
AUDIENCE_READS = {
    "group:q": frozenset({ROLE_ONLY, SHARED}),
    "group:r": frozenset({"col-other"}),
    "user:bob": frozenset({HOME, SHARED}),
}


def _caller(*claims: str, role: Role = Role.VIEWER) -> AuthInfo:
    return AuthInfo(
        subject=HOME,
        org=ORG,
        namespaces=claims or (HOME, SHARED, CALLERS_ONLY),
        roles=(role,),
        is_service_account=False,
    )


@pytest.fixture
def reads(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """MCP wired to a caller who reads its home and both collections through the real
    gate and its audience step; the sections record the namespace the search was
    addressed to and what the plan and the memory leg read."""
    import server.auth.fanout as fanout_mod
    import server.core.ratelimit as ratelimit_mod
    import server.identity.app.namespace_autoregister as autoreg
    import server.identity.app.restricted_access as restricted
    import server.identity.app.traffic_class_registry as tcr
    import server.transport.mcp_call as mcp_call
    import server.transport.mcp_outcome as mcp_outcome
    from server.memory.app.loom_search import handler as handler_mod

    seen: dict[str, Any] = {}

    async def _caller_reads(auth: Any, _role: Role, _org: str, ns: str | None, **_k: Any) -> None:
        # The caller reads what it claims, and a platform admin every namespace.
        if ns and ns not in auth.namespaces and not auth.has_role(Role.PLATFORM_ADMIN):
            raise PermissionError(f"no claim on {ns}")

    async def _audience_reads(org: str, audience: reach.Audience) -> frozenset[str]:
        return AUDIENCE_READS[audience.wire()]

    async def _mine(org: str, subject: str | None = None) -> list[str]:
        # The caller's namespaces, each kept where the gate lets the token read it.
        auth = ctx.current_auth()
        assert auth is not None
        return await ctx._gate_readable(auth, org, [HOME, ROLE_ONLY, SHARED, CALLERS_ONLY])

    async def _kinds(org: str, readable: list[str], kinds: str | None) -> list[str]:
        # A collection's kind is its name's; every other namespace here is memory-kind.
        wanted = set((kinds or settings.memory_search_fanout_kinds).split(","))
        return [ns for ns in readable if (sharing.collection_kind(ns) or "memory") in wanted]

    async def _sections(plan: Any, *_a: Any) -> tuple[dict[str, Any], Coverage]:
        seen["namespace"] = plan.input.namespace
        seen["plan"] = plan.namespaces
        # The memory search's own read (`search.scope`): the request's fan-out.
        seen["memory"] = (await fanout_mod.resolve_fanout(plan.input.org)).namespaces
        # What the legs then report cut (`loom_search.fanout`).
        seen["withheld"] = reach.withheld_namespaces()
        return answered({k: {"results": []} for k in ("memory", "knowledge", "profile")})

    async def _noop(*_a: Any, **_k: Any) -> None:
        return None

    async def _classify(*_a: Any) -> tuple[str, str]:
        return "interactive", "registry"

    async def _defaults(auth: Any, client_name: str | None = None) -> dict[str, str]:
        return {"org": ORG, "namespace": HOME, "agent": "a"}

    class _Limiter:
        def check_caller(self, *_a: Any, **_k: Any) -> None:
            return None

        def check(self, *_a: Any, **_k: Any) -> None:
            return None

    monkeypatch.setattr(authz, "_check_caller", _caller_reads)
    monkeypatch.setattr(reach, "_namespaces", _audience_reads)
    monkeypatch.setattr(reach, "state", AsyncMock(return_value="enforced"))
    monkeypatch.setattr(
        sharing, "groups_with_members", AsyncMock(return_value={"group:q", "group:r"})
    )
    monkeypatch.setattr(aliases, "verified_owner", AsyncMock(return_value="bob"))
    monkeypatch.setattr(
        "server.core.grant_cache.grant_map", AsyncMock(return_value=GrantMap(ranks={}))
    )
    monkeypatch.setattr(
        "server.auth.service_accounts.inheriting_creator", AsyncMock(return_value=None)
    )
    monkeypatch.setattr(ctx, "resolve_my_namespaces", _mine)
    monkeypatch.setattr(fanout_mod, "directory", lambda: SimpleNamespace(fanout_namespaces=_kinds))
    monkeypatch.setattr("server.auth.personal_namespace.ensure_personal_namespace_cached", _noop)
    monkeypatch.setattr(restricted, "note_restricted_access", AsyncMock(return_value=True))
    monkeypatch.setattr(autoreg, "maybe_autoregister", _noop)
    monkeypatch.setattr(tcr, "classify", _classify)
    monkeypatch.setattr(ratelimit_mod, "get_limiter", lambda: _Limiter())
    monkeypatch.setattr(handler_mod, "search_sections", _sections)
    monkeypatch.setattr(
        "server.memory.app.loom_search.plan._prepare_knowledge", AsyncMock(return_value=None)
    )
    monkeypatch.setattr(mcp_call, "_caller_defaults", _defaults)
    for mod in (mcp_call, mcp_outcome):
        monkeypatch.setattr(mod, "_emit_mcp_event", lambda *a, **k: None)
    monkeypatch.setattr(settings, "auth_required", True)
    monkeypatch.setattr(type(settings), "auth_actually_required", lambda self: True)
    monkeypatch.setattr(settings, "policy_mode", "off")
    return seen


def _call(arguments: dict[str, Any], auth: AuthInfo | None = None) -> dict[str, Any]:
    from server.transport import mcp_call

    params = {"name": "loom_search", "arguments": {"query": "coffee", **arguments}}
    call = mcp_call._call_tool(1, params, auth=auth or _caller())
    result: dict[str, Any] = asyncio.run(call)["result"]
    return result


def _search(arguments: dict[str, Any], auth: AuthInfo | None = None) -> dict[str, Any]:
    result = _call(arguments, auth)
    assert result["isError"] is False, result
    answer: dict[str, Any] = result["structuredContent"]
    return answer


def test_an_unaddressed_search_under_a_group_audience_is_served_from_a_collection_it_reads(
    reads: dict[str, Any],
) -> None:
    """Fails when the search stays on the caller's own namespace, which no group
    audience reads, so the gate refuses it as a missing namespace; or when the fan-out
    MCP resolved for the caller to address the search is served again once the audience
    is bound, so the memory leg reads the caller's home."""
    answer = _search({"audience": "group:q"})
    assert reads["namespace"] == SHARED
    assert (reads["plan"], reads["memory"]) == ((SHARED,), ())
    assert reads["withheld"] == {HOME, CALLERS_ONLY}
    assert answer["audience"] == "group:q"


def test_a_person_audience_that_reads_the_callers_home_keeps_the_search_there(
    reads: dict[str, Any],
) -> None:
    _search({"audience": "user:bob"})
    assert reads["namespace"] == HOME
    assert (reads["plan"], reads["memory"]) == ((HOME,), (HOME,))
    assert reads["withheld"] == {CALLERS_ONLY}


def test_an_audience_that_reads_none_of_the_callers_namespaces_has_nothing_to_search(
    reads: dict[str, Any],
) -> None:
    result = _call({"audience": "group:r"})
    assert result["isError"] is True
    assert result["structuredContent"]["code"] == "VALIDATION_FAILED"
    assert "nothing to search" in result["structuredContent"]["message"]
    assert "plan" not in reads


def test_a_platform_admin_search_skips_a_collection_its_role_alone_opens(
    reads: dict[str, Any],
) -> None:
    """Fails when the search falls back to the platform admin's own namespace, which the
    audience does not read, once the first collection both read is one its role alone
    opens: the gate then refuses it as a missing namespace."""
    _search({"audience": "group:q"}, _caller(HOME, SHARED, role=Role.PLATFORM_ADMIN))
    assert reads["namespace"] == SHARED
    assert (reads["plan"], reads["memory"]) == ((SHARED,), ())


def test_a_platform_admin_whose_role_alone_opens_what_the_audience_reads_has_nothing_to_search(
    reads: dict[str, Any],
) -> None:
    result = _call({"audience": "group:q"}, _caller(HOME, role=Role.PLATFORM_ADMIN))
    assert result["isError"] is True
    assert "nothing to search" in result["structuredContent"]["message"]
    assert "plan" not in reads


def test_a_namespace_the_call_names_is_never_readdressed(reads: dict[str, Any]) -> None:
    result = _call({"audience": "group:q", "namespace": HOME})
    assert result["isError"] is True
    assert result["structuredContent"]["code"] == "AUTH_INSUFFICIENT"
    assert "plan" not in reads


def test_with_no_audience_the_search_stays_on_the_callers_home_and_cuts_nothing(
    reads: dict[str, Any],
) -> None:
    _search({})
    assert reads["namespace"] == HOME
    assert (reads["plan"], reads["memory"]) == ((HOME,), (HOME,))
    assert reads["withheld"] == frozenset()


def _fetch(items: list[dict[str, str]], **sent: Any) -> Any:
    """A `loom_fetch` of `items` whose filled-in namespace is the caller's home."""
    from server.knowledge.api.models_knowledge import KnowledgeGetInput

    return KnowledgeGetInput.model_validate({"org": ORG, "namespace": HOME, "items": items, **sent})


def _addressed(
    input: Any,
    audience: str | None,
    *,
    named: bool = False,
    assistant: bool = False,
    auth: AuthInfo | None = None,
) -> tuple[Any, dict[str, Any]]:
    """`input` as MCP addresses it for `auth` (the caller by default) under `audience`, on
    an assistant connection when `assistant`, and the ledger's arguments."""
    import server.transport.mcp_call as mcp_call
    from server.observability.assistant_call import set_assistant_call

    arguments: dict[str, Any] = {}
    bound = reach.Reach(org=ORG, audience=reach.parse_audience(audience or ""))

    async def run() -> Any:
        set_assistant_call(assistant)
        with reach.bound(bound):
            return await mcp_call._address_for_audience(
                1, input, arguments, auth or _caller(), "r", addressed=named
            )

    return asyncio.run(run()), arguments


@pytest.mark.parametrize(
    ("items", "expected"),
    [
        # The first item's namespace both read, past one the audience does not read.
        ([(CALLERS_ONLY, "a.md"), (SHARED, "b.md")], SHARED),
        # And past one the audience reads and the caller does not.
        ([(ROLE_ONLY, "a.md"), (SHARED, "b.md")], SHARED),
        # None both read: the first item's, which the gate refuses as missing.
        ([(CALLERS_ONLY, "a.md"), ("col-other", "b.md")], CALLERS_ONLY),
    ],
)
def test_an_unaddressed_fetch_of_items_is_addressed_to_an_items_namespace(
    reads: dict[str, Any], items: list[tuple[str, str]], expected: str
) -> None:
    """Fails when a `loom_fetch` of items that named no namespace keeps the filled-in
    home under a group audience, which never reads it: the gate would refuse the whole
    call though its items name namespaces the audience reads; or when it is addressed to
    one the audience reads and the caller does not, which the gate refuses."""
    asked = _fetch([{"namespace": ns, "source_uri": uri} for ns, uri in items])
    out, arguments = _addressed(asked, "group:q")
    assert out.namespace == arguments["namespace"] == expected
    assert out.items == asked.items


def test_a_fetch_of_items_keeps_its_namespace_where_an_item_reads_in_it(
    reads: dict[str, Any],
) -> None:
    """An item that names no namespace reads in the filled-in one, so the call keeps it,
    and so does a call that named one, and one with no audience."""
    mixed = _fetch([{"source_uri": "a.md"}, {"namespace": SHARED, "source_uri": "b.md"}])
    assert _addressed(mixed, "group:q") == (mixed, {})
    named = _fetch([{"namespace": SHARED, "source_uri": "b.md"}])
    assert _addressed(named, "group:q", named=True) == (named, {})
    assert _addressed(named, None) == (named, {})


# A mirror's name, which the gate opens to no token.
MIRROR = "acl-0123456789abcdef01234567"


def _refusal(
    monkeypatch: pytest.MonkeyPatch,
    tool: str,
    arguments: dict[str, Any],
    auth: AuthInfo,
    audience_reads: frozenset[str],
) -> dict[str, Any]:
    """The refusal of the MCP call of `tool` with `arguments` by `auth` while its audience
    reads `audience_reads`, its request id aside."""
    from server.transport import mcp_call

    async def _reads(org: str, audience: reach.Audience) -> frozenset[str]:
        return audience_reads

    monkeypatch.setattr(reach, "_namespaces", _reads)
    # A copy: MCP fills in and readdresses the arguments it is handed.
    params = {"name": tool, "arguments": copy.deepcopy(arguments)}
    result: dict[str, Any] = asyncio.run(mcp_call._call_tool(1, params, auth=auth))["result"]
    assert result["isError"] is True, result
    return {k: v for k, v in result["structuredContent"].items() if k != "request_id"}


def _items_of(*namespaces: str) -> list[dict[str, str]]:
    return [{"namespace": ns, "source_uri": f"{n}.md"} for n, ns in enumerate(namespaces)]


def test_a_refused_fetch_of_items_does_not_tell_what_the_audience_reads(
    reads: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a `loom_fetch` of items is addressed by what the audience reads alone:
    an item's namespace the caller does not read is then chosen when the audience reads
    it, so the refusal names it, and names the first item's when the audience does not,
    which tells the caller what the audience reads where the caller cannot."""
    sent = {"items": _items_of(CALLERS_ONLY, "col-other"), "audience": "group:r"}

    # `group:r` reads `col-other`, which the caller does not, and then reads nothing.
    assert _refusal(monkeypatch, "loom_fetch", sent, _caller(), frozenset({"col-other"})) == (
        _refusal(monkeypatch, "loom_fetch", sent, _caller(), frozenset())
    )


@pytest.mark.parametrize(
    ("tool", "sent"),
    [
        ("loom_fetch", {"items": _items_of(CALLERS_ONLY, SHARED)}),
        ("loom_search", {"query": "launch"}),
    ],
)
def test_a_grants_only_bots_refusal_does_not_tell_what_the_audience_reads(
    reads: dict[str, Any], monkeypatch: pytest.MonkeyPatch, tool: str, sent: dict[str, Any]
) -> None:
    """Fails when MCP addresses a grants-only bot's read under an audience: the op gate
    refuses that read whatever it names, so a refusal on the namespace chosen by what the
    audience reads, or `nothing to search`, tells the bot what the audience reads."""
    from server.auth.bot_flags import BotFlags

    bot = AuthInfo(
        subject="sa:triage",
        org=ORG,
        namespaces=(HOME, SHARED, CALLERS_ONLY),
        roles=(Role.VIEWER,),
        is_service_account=True,
        bot_flags=BotFlags(grants_only=True),
    )
    sent = sent | {"audience": "group:r"}
    refused = _refusal(monkeypatch, tool, sent, bot, frozenset({SHARED}))
    assert refused == _refusal(monkeypatch, tool, sent, bot, frozenset())
    assert refused["code"] == "AUTH_INSUFFICIENT"


def test_a_pinned_persons_audience_is_decided_by_the_tokens_own_spelling(
    reads: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a token pinned to its person's rows has another person's audience
    looked up: the read scope refuses every narrowed read of it `audience_user_rows`, so
    a person who does not exist, or a directory that cannot be read, answered 422
    `audience_unresolved` where a person who exists answered 403. The caller named by the
    token's own spelling is served; another spelling of it is refused, fail closed."""
    pinned = AuthInfo(
        subject=HOME,
        org=ORG,
        namespaces=(HOME, SHARED, CALLERS_ONLY),
        roles=(Role.VIEWER,),
        is_service_account=False,
        read_scope="own_user",
        read_user_id=HOME,
    )
    looked_up: list[str] = []
    owners: dict[str, Any] = {}

    async def _owner(org: str, name: str) -> str | None:
        looked_up.append(name)
        if isinstance(owners.get("unreadable"), Exception):
            raise owners["unreadable"]
        return owners.get(name)

    monkeypatch.setattr(aliases, "verified_owner", _owner)
    answers = []
    for directory in (
        {"bob": "bob", f"{HOME}@corp.example": HOME},  # each exists
        {},  # neither does
        {"unreadable": RuntimeError("the directory cannot be read")},
    ):
        owners.clear()
        owners.update(directory)
        for named in ("user:bob", f"user:{HOME}@corp.example"):
            result = _call({"audience": named, "namespace": SHARED}, pinned)
            assert result["isError"] is True, result
            answers.append(
                {k: v for k, v in result["structuredContent"].items() if k != "request_id"}
            )
    assert all(a == answers[0] for a in answers), answers
    assert (answers[0]["code"], answers[0]["reason"]) == ("AUTH_INSUFFICIENT", "audience_user_rows")
    assert looked_up == []
    owners.clear()
    owners[HOME] = HOME
    assert _search({"audience": f"User:{HOME}", "namespace": SHARED}, pinned)["audience"] == (
        f"user:{HOME}"
    )


def test_a_refused_subjects_fetch_of_items_is_refused_whatever_the_audience_reads(
    reads: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a `loom_fetch` of items is addressed for a subject the gate refuses
    (`ActedForRefused`): without cells nothing before the addressing checks the subject,
    so the first item's check raises it. The call must answer the gate's refusal of the
    subject, the same whatever the audience reads, rather than fail or name a namespace."""
    from server.auth import tenancy

    caller_reads = authz._check_caller

    async def _subject_first(auth: Any, role: Role, org: str, ns: str | None, **k: Any) -> None:
        # The gate's own order: the subject the token acts for, then its claims.
        await tenancy.acted_for_and_held(org, auth)
        await caller_reads(auth, role, org, ns, **k)

    async def _refused(org: str | None, auth: Any, **_k: Any) -> None:
        raise authz.ActedForRefused("the subject this request acts for is revoked")

    monkeypatch.setattr(settings, "cell", "")
    monkeypatch.setattr(authz, "_check_caller", _subject_first)
    monkeypatch.setattr(tenancy, "acted_for_and_held", _refused)
    sent = {"items": _items_of(CALLERS_ONLY, SHARED), "audience": "group:q"}
    refused = _refusal(monkeypatch, "loom_fetch", sent, _caller(), frozenset({SHARED}))
    assert refused == _refusal(monkeypatch, "loom_fetch", sent, _caller(), frozenset())
    assert (refused["code"], refused["reason"]) == ("AUTH_INSUFFICIENT", "subject_refused")


def test_an_items_mirror_namespace_is_never_chosen(
    reads: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A mirror's name the caller claims and the audience reads is passed over, as the
    gate refuses it to every token; first among items none of which both read, it is the
    namespace the gate refuses, in the mirror's words."""
    caller_reads = authz._check_caller

    async def _mirror_refused(auth: Any, role: Role, org: str, ns: str | None, **k: Any) -> None:
        # The gate's own claims check, which refuses a mirror's name before any read.
        if ns == MIRROR:
            await authz._check_branch_claims(auth, role, org, ns)
        await caller_reads(auth, role, org, ns, **k)

    async def _audience_reads(org: str, audience: reach.Audience) -> frozenset[str]:
        return frozenset({MIRROR, SHARED})

    monkeypatch.setattr(authz, "_check_caller", _mirror_refused)
    monkeypatch.setattr(reach, "_namespaces", _audience_reads)
    claims = (HOME, MIRROR, SHARED, CALLERS_ONLY)
    asked = _fetch(_items_of(MIRROR, SHARED))
    out, _ = _addressed(asked, "group:q", auth=_caller(*claims))
    assert out.namespace == SHARED
    sent = {"items": _items_of(MIRROR, CALLERS_ONLY), "audience": "group:r"}
    refused = _refusal(monkeypatch, "loom_fetch", sent, _caller(*claims), frozenset({MIRROR}))
    assert refused["code"] == "AUTH_INSUFFICIENT"
    assert RESERVED_REFUSED in refused["error"]


def _search_of_home() -> Any:
    """A `loom_search` whose filled-in namespace is the caller's home."""
    from server.memory.api.models_loom_search import SearchInput

    return SearchInput.model_validate({"org": ORG, "namespace": HOME, "query": "coffee"})


def _rows_of_refusals(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, str]]:
    """The (op, code) of each row MCP writes for a call refused before its handler."""
    import server.transport.mcp_call as mcp_call

    ledgered: list[tuple[str, str]] = []

    def _refused(op_name: str, arguments: dict[str, Any], *, error_code: str, **_k: Any) -> bool:
        ledgered.append((op_name, error_code))
        return True

    monkeypatch.setattr(mcp_call, "_emit_refused", _refused)
    return ledgered


def _audience_read_raises(monkeypatch: pytest.MonkeyPatch, raised: LoomServerError) -> None:
    async def _unreadable(org: str, audience: reach.Audience) -> frozenset[str]:
        raise raised

    monkeypatch.setattr(reach, "_namespaces", _unreadable)


def _directory_unread() -> BackendUnavailableError:
    return BackendUnavailableError(
        "the namespace directory could not be read; retry shortly",
        reason="audience_directory_unread",
        retryable=True,
    )


@pytest.mark.parametrize("op_name", ["knowledge.get", "search.query"])
@pytest.mark.parametrize("status", [503, 409])
def test_an_error_met_while_a_call_is_addressed_for_its_audience_is_ledgered_and_answered(
    reads: dict[str, Any], monkeypatch: pytest.MonkeyPatch, op_name: str, status: int
) -> None:
    """A `loom_fetch` of items and a `loom_search`, each addressed under an audience whose
    namespaces the read raises for. Fails when the call is addressed anyway, is answered
    as a refusal of a namespace, or leaves the tool call as a raise, which answers the HTTP
    request with no JSON-RPC frame: a 5xx is the server's failure, the error a gate's 503
    gets, and a 4xx the caller's to fix, a tool result with its code. Each is ledgered
    once."""
    from server.transport.mcp_config import TOOL_EXEC_FAILED

    raised: LoomServerError = _directory_unread() if status == 503 else WrongCellError(ORG)
    ledgered = _rows_of_refusals(monkeypatch)
    _audience_read_raises(monkeypatch, raised)
    asked = _fetch(_items_of(CALLERS_ONLY, SHARED)) if op_name == "knowledge.get" else None
    out, _ = _addressed(asked or _search_of_home(), "group:q")
    assert ledgered == [(op_name, raised.code)]
    if raised.status_code < 500:
        result = out["result"]
        assert result["isError"] is True, out
        body = result["structuredContent"]
        assert (body["code"], body["status"]) == ("WRONG_CELL", 409)
        return
    assert "result" not in out, out
    error = out["error"]
    assert (out["id"], error["code"]) == (1, TOOL_EXEC_FAILED)
    assert error["message"].startswith(f"{op_name} did not run. BACKEND_UNAVAILABLE")
    data = error["data"]
    assert (data["code"], data["status"], data["op"]) == (raised.code, 503, op_name)
    assert data["reason"] == "audience_directory_unread"


def test_a_search_whose_audience_cannot_be_read_answers_the_gates_503(
    reads: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Through the tool call. Fails when the unread audience of a `loom_search` that names
    no namespace leaves the call as a raise: it is the error a gate's 503 gets, with the
    code its one ledger row has, and nothing is read for the search."""
    import server.transport.mcp_call as mcp_call
    from server.transport.mcp_config import TOOL_EXEC_FAILED

    ledgered = _rows_of_refusals(monkeypatch)
    _audience_read_raises(monkeypatch, _directory_unread())
    params = {"name": "loom_search", "arguments": {"query": "coffee", "audience": "group:q"}}
    out = asyncio.run(mcp_call._call_tool(1, params, auth=_caller()))
    assert "result" not in out, out
    error = out["error"]
    assert error["code"] == TOOL_EXEC_FAILED
    assert error["message"].startswith("search.query did not run. BACKEND_UNAVAILABLE")
    data = error["data"]
    assert (data["code"], data["status"]) == ("BACKEND_UNAVAILABLE", 503)
    assert data["op"] == "search.query"
    assert ledgered == [("search.query", "BACKEND_UNAVAILABLE")]
    assert "plan" not in reads  # nothing was read for the call


def test_a_bots_read_for_a_person_whose_bot_row_cannot_be_read_answers_the_gates_503(
    reads: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the audience step answers an unread bot row as a tool result: a 503 has
    no refusal body, so that result names `BAD_REQUEST` with no status and no wait, an
    input error the caller does not retry, while the ledger row names
    `BACKEND_UNAVAILABLE`. It is the error a gate's 503 gets, with the code the row has."""
    import server.transport.mcp_call as mcp_call
    from server.auth import bot_flags
    from server.transport.mcp_config import TOOL_EXEC_FAILED

    bot = AuthInfo(
        subject="sa:triage",
        org=ORG,
        namespaces=(HOME, SHARED, CALLERS_ONLY),
        roles=(Role.VIEWER,),
        is_service_account=True,
    )
    unread = AsyncMock(side_effect=BackendUnavailableError("cannot read the bot's row"))
    ledgered: list[tuple[str, str]] = []

    def _refused(op_name: str, arguments: dict[str, Any], *, error_code: str, **_k: Any) -> bool:
        ledgered.append((op_name, error_code))
        return True

    monkeypatch.setattr(bot_flags, "for_subject", unread)
    monkeypatch.setattr(mcp_call, "_emit_refused", _refused)
    arguments = {"query": "coffee", "audience": "user:bob", "namespace": SHARED}
    called = mcp_call._call_tool(1, {"name": "loom_search", "arguments": arguments}, auth=bot)
    out = asyncio.run(called)
    unread.assert_awaited_once_with(ORG, "triage")
    assert "result" not in out, out
    error = out["error"]
    assert error["code"] == TOOL_EXEC_FAILED
    assert error["message"].startswith("search.query did not run. BACKEND_UNAVAILABLE")
    data = error["data"]
    assert (data["code"], data["status"]) == ("BACKEND_UNAVAILABLE", 503)
    assert (data["op"], data["retry_after_s"]) == ("search.query", 1)
    assert ledgered == [("search.query", "BACKEND_UNAVAILABLE")]
    assert "plan" not in reads  # nothing was read for the call


def test_an_assistant_connections_search_keeps_the_namespace_the_connection_set(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when an assistant connection's `loom_search`, which reads the connection's
    namespace alone, is moved to another namespace under an audience that does not read
    it: the gate refuses it as a missing namespace instead."""
    from server.memory.api.models_loom_search import SearchInput

    async def audience_reads(org: str, audience: reach.Audience) -> frozenset[str]:
        return AUDIENCE_READS[audience.wire()]

    monkeypatch.setattr(reach, "_namespaces", audience_reads)
    search = SearchInput(org=ORG, namespace=HOME, query="launch")
    assert _addressed(search, "group:q", assistant=True) == (search, {})


@pytest.fixture
def over_http(reads: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> Callable[..., int]:
    """`search.query`, or another op of `HTTP_OPS`, posted to the op endpoint by the
    caller, wired as `reads` wires MCP; each call answers the response's status."""
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    import server.auth.bearer as bearer_mod
    from server.operations.registry import OPERATIONS_BY_NAME
    from server.transport import http as http_mod

    monkeypatch.setattr(http_mod, "ALL_OPERATIONS", [OPERATIONS_BY_NAME[n] for n in HTTP_OPS])
    monkeypatch.setattr(bearer_mod, "authenticate_token", AsyncMock(return_value=_caller()))
    monkeypatch.setattr(http_mod, "_emit_event", lambda *a, **k: None)
    app = FastAPI()
    app.include_router(http_mod.build_router())
    client = TestClient(app)

    def post(sent: dict[str, Any], op: str = "search.query", **headers: str) -> int:
        body = {"org": ORG, **({"query": "coffee"} if op == "search.query" else {}), **sent}
        sent_headers = {"Authorization": "Bearer t", **headers}
        return int(client.post(f"/v1/{op}", json=body, headers=sent_headers).status_code)

    return post


# The ops `over_http` serves: the search, and an op whose answer a key replays.
HTTP_OPS = ("search.query", "knowledge.dedup_list")


@pytest.fixture
def reads_all(monkeypatch: pytest.MonkeyPatch) -> None:
    """Every audience reads every namespace the caller does, so nothing is cut."""

    async def _reads_all(org: str, audience: reach.Audience) -> frozenset[str]:
        return frozenset({HOME, ROLE_ONLY, SHARED, CALLERS_ONLY})

    monkeypatch.setattr(reach, "_namespaces", _reads_all)


def _counted(over_mcp: Callable[[], Any], over_http: Callable[[], int]) -> tuple[Any, ...]:
    """What `loom.read.audience` counted for one call over MCP, then over HTTP, and each
    call's answer: the MCP result, then the HTTP status."""
    from server.observability import metrics

    counts: list[list[str]] = []
    answers: list[Any] = []
    for call in (over_mcp, over_http):
        ticked: list[str] = []
        with pytest.MonkeyPatch.context() as mp:
            mp.setattr(metrics, "record_read_audience", ticked.append)
            answers.append(call())
        counts.append(ticked)
    return counts[0], counts[1], *answers


@pytest.mark.parametrize(
    ("namespace", "counted"),
    [
        # The caller's own check refuses it, so the audience decided nothing.
        ("col-nope", []),
        # The caller reads it and the audience does not: the audience cut it.
        (CALLERS_ONLY, ["withheld"]),
    ],
)
def test_a_refused_call_is_counted_alike_over_mcp_and_http(
    over_http: Callable[..., int], namespace: str, counted: list[str]
) -> None:
    """Fails when MCP, which answers the gate's refusal as a tool result, counts the call
    `served` while HTTP, which raises it, counts nothing: a refused call is never
    `served`, and both transports count it alike."""
    sent = {"audience": "group:q", "namespace": namespace}
    mcp, http, result, status = _counted(lambda: _call(sent), lambda: over_http(sent))
    assert (result["isError"], status) == (True, 403)
    assert mcp == http == counted


def test_a_reply_past_its_budget_is_not_counted_served(
    over_http: Callable[..., int], reads_all: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when `served` is counted once the handler answers, before the reply is
    built: a reply that does not fit its budget is refused, and no reply is sent."""
    from server.core.errors import ReplyBudgetTooSmallError
    from server.transport import http as http_mod
    from server.transport import mcp_outcome

    async def _too_small(*_a: Any, **_k: Any) -> Any:
        raise ReplyBudgetTooSmallError(min_reply_chars=100, bound_by="call", chars=1, narrow=())

    for mod in (http_mod, mcp_outcome):
        monkeypatch.setattr(mod, "fit_answer", _too_small)
    sent = {"audience": "group:q", "namespace": SHARED}
    mcp, http, result, status = _counted(lambda: _call(sent), lambda: over_http(sent))
    assert (result["isError"], status) == (True, 422)
    assert mcp == http == []


Calls = tuple[Callable[[], dict[str, Any]], Callable[[], int]]


def _answered(over_http: Callable[..., int], monkeypatch: pytest.MonkeyPatch) -> Calls:
    """A search its handler answers, over MCP and over HTTP."""
    sent = {"audience": "group:q", "namespace": SHARED}
    return (lambda: _call(sent)), (lambda: over_http(sent))


def _replayed(over_http: Callable[..., int], monkeypatch: pytest.MonkeyPatch) -> Calls:
    """A `knowledge.dedup_list` sent with a key whose stored answer replays, over MCP and
    over HTTP: no handler runs."""
    from server.core import idempotency
    from server.transport import gates, mcp_call

    stored = idempotency.CacheHit(status_code=200, body={"doc_clusters": []}, headers={})
    monkeypatch.setattr(
        idempotency, "check", AsyncMock(return_value=idempotency.CacheResult(stored, False))
    )
    monkeypatch.setattr(gates, "_stored_answer_admitted", AsyncMock(return_value=True))
    sent = {"audience": "group:q", "namespace": SHARED}

    def over_mcp() -> dict[str, Any]:
        arguments = {**sent, "idempotency_key": "k"}
        params = {"name": "loom_knowledge_dedup_list", "arguments": arguments}
        answer: dict[str, Any] = asyncio.run(mcp_call._call_tool(1, params, auth=_caller()))
        result: dict[str, Any] = answer["result"]
        return result

    over = {"Idempotency-Key": "k"}
    return over_mcp, lambda: over_http(sent, "knowledge.dedup_list", **over)


@pytest.mark.parametrize("calls", [_answered, _replayed], ids=["answered", "replayed"])
def test_a_served_call_is_counted_alike_over_mcp_and_http(
    over_http: Callable[..., int],
    reads_all: None,
    monkeypatch: pytest.MonkeyPatch,
    calls: Callable[..., Calls],
) -> None:
    """Fails when a transport does not count `served` for a reply its handler answered,
    or for a stored answer a key replays, which no handler runs for."""
    mcp, http, result, status = _counted(*calls(over_http, monkeypatch))
    assert (result["isError"], status) == (False, 200), result
    assert mcp == http == ["served"]

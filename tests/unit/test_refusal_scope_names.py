"""A refusal names the org and namespace a request sent as one quoted name, with line
breaks and control characters escaped, and as `(name not shown)` when the pair cannot be
listed: on HTTP and MCP, in the role gate, the collection gate, the member claim refusal,
the history policy refusal and the index refusal. The index refusal's `namespace` field
is present only for a namespace that can be listed. The ledger row of a refused call
shows a placeholder where the scope stood, and no log line holds the name."""

from __future__ import annotations

import asyncio
import dataclasses
import json
import logging
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest
from pydantic import BaseModel

import server.auth.authz as authz
import server.auth.bearer as bearer_mod
import server.code.app.member_writes as member_writes
from server.auth import sharing
from server.auth.jwt import AuthInfo
from server.core.errors import IdentityIncompleteError, register_exception_handler
from server.core.listed_names import NAME_NOT_SHOWN, quoted_name, quoted_scope
from server.identity.app import policy_gate
from server.identity.domain import policy_rules
from server.operations import registry
from server.operations.base import Operation, Role
from server.transport import gates
from server.transport import mcp as mcp_mod
from tests.unit.nesting_transports import Transports, probe, wire

# `wire` serves with the role gate stubbed; these cases put it back.
_AUTHORIZE_OP = member_writes.authorize_op

ORG = "o"
# A pair of 2,044 characters is the longest plain one an answer lists.
_NAMES = {
    "long": "x" * 100_000,
    "past-bound": "x" * 2_043,
    "line-break": "a\nb",
    "control": "a\x1b[31mb\x00c",
    "at-bound": "x" * 2_042,
    "plain": "team-alpha",
}
_LISTED = ("line-break", "control", "at-bound", "plain")
_UNLISTED = ("long", "past-bound")
_ALL = pytest.mark.parametrize("name_id", sorted(_NAMES))
# What the ledger row holds where a quoted span stood.
_SPAN = "'…'"
_MCP_TAIL = "\n(auth: do not retry unchanged)"


def _token(kind: str) -> AuthInfo:
    """`uncovered`: a claim that does not cover the namespace. `star-viewer`: a `*` claim
    below the write op's role. `scoped`: a scoped token that names another namespace.
    `every-org`: a token that acts in every org."""
    base: dict[str, Any] = {"subject": "alice", "org": ORG, "is_service_account": True}
    if kind == "uncovered":
        return AuthInfo(namespaces=("n",), roles=(Role.VIEWER,), **base)
    if kind == "star-viewer":
        return AuthInfo(namespaces=("*",), roles=(Role.VIEWER,), **base)
    if kind == "scoped":
        return AuthInfo(namespaces=("n",), roles=(), ns_roles=(("n", "viewer"),), **base)
    assert kind == "every-org"
    return AuthInfo(namespaces=("*",), roles=(Role.PLATFORM_ADMIN,), **{**base, "org": "*"})


# Each role refusal of the three tokens: the op it is refused on, and the words before
# and after the scope.
_REFUSALS: dict[str, tuple[str, str, str]] = {
    "uncovered": ("read", "cannot access ", " (JWT namespaces + no grant)"),
    "star-viewer": ("write", "a grant from an admin of ", ", or a token minted with WRITER"),
    "scoped": ("read", "VIEWER required on ", "; token grants no access there."),
}
_TOKENS = pytest.mark.parametrize("kind", sorted(_REFUSALS))


class _Named(BaseModel):
    org: str = ""
    namespace: str
    agent: str = "-"


class _Out(BaseModel):
    ran: bool = True


@dataclasses.dataclass
class _Env:
    wired: Transports
    rows: list[Any]
    ops: dict[str, Operation]
    monkeypatch: pytest.MonkeyPatch

    def sign_in(self, kind: str) -> AuthInfo:
        """Every later call carries the token `kind` names."""
        token = _token(kind)
        self.wired.auth = token
        self.monkeypatch.setattr(bearer_mod, "authenticate_token", AsyncMock(return_value=token))
        self.monkeypatch.setattr(mcp_mod, "_verify_bearer", AsyncMock(return_value=token))
        return token

    def refused_over_http(self, kind: str, name: str) -> Any:
        self.sign_in(kind)
        return self.wired.post(self.ops[_REFUSALS[kind][0]], {"org": ORG, "namespace": name})

    def refused_past_the_screen(self, kind: str, name: str) -> dict[str, Any]:
        """The tool call as the dispatcher runs it once the namespace screen has passed."""
        self.sign_in(kind)
        return self.wired.call(self.ops[_REFUSALS[kind][0]], {"org": ORG, "namespace": name})

    def refused_over_mcp(self, kind: str, name: str) -> dict[str, Any]:
        """The tool call through `/mcp`: the JSON-RPC `result`."""
        self.sign_in(kind)
        op = self.ops[_REFUSALS[kind][0]]
        answer = self.wired.frames(op, {"org": ORG, "namespace": name}, batch=False)
        return answer.json()["result"]  # type: ignore[no-any-return]


@pytest.fixture
def plane(monkeypatch: pytest.MonkeyPatch) -> None:
    """No repository is configured, nobody holds a grant and nothing is restricted or
    closed."""
    import server.code.domain.index.repos as repos
    from server.identity.app import namespace_classification

    async def _no_grant(_org: str, _ns: str, _subject: str) -> None:
        return None

    async def _not_restricted(_org: str, _ns: str) -> bool:
        return False

    monkeypatch.setattr(repos, "config_entry", lambda _org, _ns: None)
    monkeypatch.setattr(authz, "_lookup_grant", _no_grant)
    monkeypatch.setattr(authz, "may_be_restricted", _not_restricted)
    monkeypatch.setitem(namespace_classification._closed, ORG, frozenset())


@pytest.fixture
def env(monkeypatch: pytest.MonkeyPatch, plane: None) -> _Env:
    """A viewer's read, a writer's write and a code read behind both transports, with the
    role gate as in service and each ledger row kept."""
    rows: list[Any] = []

    async def _run(_inp: Any) -> _Out:
        return _Out()

    ops = {
        "read": probe("test.refusal_read", _Named, _Out, _run, writes=False),
        "write": dataclasses.replace(
            probe("test.refusal_write", _Named, _Out, _run), required_role=Role.WRITER
        ),
        "code": probe("code.refusal_probe", _Named, _Out, _run, writes=False),
    }
    wired = wire(monkeypatch, list(ops.values()), rows)
    register_exception_handler(wired.app)
    for op in ops.values():
        monkeypatch.setitem(registry.OPERATIONS_BY_NAME, op.name, op)
    monkeypatch.setattr(member_writes, "authorize_op", _AUTHORIZE_OP)
    return _Env(wired=wired, rows=rows, ops=ops, monkeypatch=monkeypatch)


def _holds_no_run_of(text: str, name: str, length: int) -> bool:
    """Whether `text` holds no `length` characters in a row of `name`."""
    return len(name) < length or name[:length] not in text


def _error_of(row: Any) -> str:
    return str(row.args.get("error", ""))


# ------------------------------------------------------------------ the rule


def test_quoted_scope_is_the_pair_as_one_listed_name() -> None:
    """Fails when the org and namespace are quoted apart, cut, or shown past the bound on
    listed names: the pair is one name, whole and escaped, or `(name not shown)`."""
    assert quoted_scope("o", "team-alpha") == "'o/team-alpha'"
    assert quoted_scope("o", "a\nb") == "'o/a\\nb'"
    assert quoted_scope("o", _NAMES["at-bound"]) == repr("o/" + _NAMES["at-bound"])
    assert quoted_scope("o", _NAMES["past-bound"]) == NAME_NOT_SHOWN
    assert quoted_scope("o", "a\ud800b") == NAME_NOT_SHOWN
    assert quoted_scope("o", "team-alpha") == quoted_name("o/team-alpha")


# ------------------------------------------------------------------ the role gate


@_ALL
@_TOKENS
def test_a_role_refusal_names_the_scope_quoted_or_not_shown(
    env: _Env, kind: str, name_id: str
) -> None:
    """Fails when a role refusal over HTTP names the scope bare, repeats a line break or a
    control character of it, or repeats any part of a scope that cannot be listed."""
    name = _NAMES[name_id]
    _, before, after = _REFUSALS[kind]
    refused = env.refused_over_http(kind, name)
    assert refused.status_code == 403
    detail = refused.json()["detail"]
    assert detail["code"] == "AUTH_INSUFFICIENT"
    assert f"{before}{quoted_scope(ORG, name)}{after}" in detail["message"]
    assert detail["message"].isprintable()
    if name_id in _UNLISTED:
        assert NAME_NOT_SHOWN in detail["message"]
        assert _holds_no_run_of(detail["message"], name, 32)
        assert len(refused.content) < 2_000


@pytest.mark.parametrize("name_id", _LISTED)
def test_a_role_refusal_over_mcp_names_the_scope_the_same_way(env: _Env, name_id: str) -> None:
    """Fails when the MCP role refusal differs from the HTTP one after its
    `role check failed for <op>: ` lead, or holds a raw line break or control character
    of the scope. The text block is that error and the transport's own last line."""
    name = _NAMES[name_id]
    over_http = env.refused_over_http("star-viewer", name).json()["detail"]["message"]
    result = env.refused_over_mcp("star-viewer", name)
    body = result["structuredContent"]
    assert result["isError"] is True and body["code"] == "AUTH_INSUFFICIENT"
    assert body["error"] == f"role check failed for test.refusal_write: {over_http}"
    assert body["error"].isprintable()
    assert result["content"][0]["text"] == body["error"] + _MCP_TAIL


@pytest.mark.parametrize("name_id", _UNLISTED)
def test_a_role_refusal_past_the_mcp_screen_shows_no_unlisted_scope(
    env: _Env, name_id: str
) -> None:
    """Fails when the tool call's own role refusal repeats a scope that cannot be listed:
    the text holds `(name not shown)` and the result stays small."""
    name = _NAMES[name_id]
    result = env.refused_past_the_screen("star-viewer", name)
    text = result["content"][0]["text"]
    assert result["isError"] is True
    assert result["structuredContent"]["code"] == "AUTH_INSUFFICIENT"
    assert f"a grant from an admin of {NAME_NOT_SHOWN}, or" in text
    assert text.isprintable() and _holds_no_run_of(text, name, 32)
    assert len(json.dumps(result)) < 2_000


# ------------------------------------------------------------------ the ledger row


def _row_holds_a_placeholder(row: Any, kind: str, name_id: str) -> None:
    name, error = _NAMES[name_id], _error_of(row)
    placeholder = _SPAN if name_id in _LISTED else NAME_NOT_SHOWN
    assert f"{_REFUSALS[kind][1]}{placeholder}" in error, error
    assert error.isprintable()
    assert _holds_no_run_of(error, name, 16)
    assert not {"\n", "\x1b", "\x00"} & set(error)


@_ALL
@_TOKENS
def test_the_ledger_row_of_a_refused_scope_shows_a_placeholder_over_http(
    env: _Env, kind: str, name_id: str
) -> None:
    """Fails when the row of a refused HTTP call keeps letters, a line break or a control
    character of the scope the call sent: a scope that can be listed reads `'…'`, one
    that cannot reads `(name not shown)`."""
    assert env.refused_over_http(kind, _NAMES[name_id]).status_code == 403
    (row,) = env.rows
    assert row.args["error_class"] == "PermissionError"
    _row_holds_a_placeholder(row, kind, name_id)


@_ALL
@_TOKENS
def test_the_ledger_row_of_a_refused_scope_shows_a_placeholder_over_mcp(
    env: _Env, kind: str, name_id: str
) -> None:
    """Fails when the row of a refused MCP call keeps letters, a line break or a control
    character of the scope the call sent. A `*` claim is refused by the op gate through
    `/mcp` for a name that can be listed; every other case is the tool call's own gate."""
    name = _NAMES[name_id]
    if kind == "star-viewer" and name_id in _LISTED:
        result = env.refused_over_mcp(kind, name)
    else:
        result = env.refused_past_the_screen(kind, name)
    assert result["structuredContent"]["code"] == "AUTH_INSUFFICIENT"
    (row,) = env.rows
    assert row.args["error_class"] == "PermissionError"
    _row_holds_a_placeholder(row, kind, name_id)


# ------------------------------------------------------------------ the index refusal


@_ALL
def test_an_index_refusal_over_http_names_the_scope_quoted_or_not_shown(
    env: _Env, name_id: str
) -> None:
    """Fails when the 403 of a code op repeats a namespace that cannot be listed, in its
    message or in `detail.namespace`: the field is the namespace as sent when it can be
    listed and is absent otherwise; `reason` and `retry` are as they are."""
    name = _NAMES[name_id]
    env.sign_in("uncovered")
    refused = env.wired.post(env.ops["code"], {"org": ORG, "namespace": name})
    assert refused.status_code == 403
    detail = refused.json()["detail"]
    assert detail["code"] == "AUTH_INSUFFICIENT"
    assert detail["reason"] == "NO_REPO_ACCESS" and detail["retry"] is False
    assert f"cannot access {quoted_scope(ORG, name)} " in detail["message"]
    assert detail["message"].isprintable()
    if name_id == "long":
        assert "namespace" not in detail
        assert len(refused.content) < 2_000
    else:  # past the pair's bound the namespace alone can still be listed
        assert detail["namespace"] == name


@_ALL
def test_an_index_refusal_over_mcp_names_the_scope_quoted_or_not_shown(
    env: _Env, name_id: str
) -> None:
    """Fails when the MCP refusal of a code tool names the index or the namespace to
    request bare, or repeats one that cannot be listed in its text or its `namespace`
    field."""
    name = _NAMES[name_id]
    env.sign_in("uncovered")
    result = env.wired.call(env.ops["code"], {"org": ORG, "namespace": name})
    body, text = result["structuredContent"], result["content"][0]["text"]
    assert body["code"] == "AUTH_INSUFFICIENT"
    assert body["reason"] == "NO_REPO_ACCESS" and body["retry"] is False
    assert f"cannot read the index {quoted_scope(ORG, name)}. " in text
    assert f"request access to {quoted_name(name)} from" in text
    assert text == body["error"] and text.isprintable()
    if name_id == "long":
        assert text.count(NAME_NOT_SHOWN) == 2 and "namespace" not in body
        assert len(json.dumps(result)) < 2_000
    else:  # past the pair's bound the namespace alone can still be listed
        assert body["namespace"] == name
    if name_id == "line-break":
        assert "cannot read the index 'o/a\\nb'" in text
        assert "request access to 'a\\nb'" in text


# ------------------------------------------------------------------ texts that quote already


@pytest.mark.parametrize("name_id", ["plain", "line-break", "long"])
def test_identity_incomplete_names_the_namespace_within_the_bound(env: _Env, name_id: str) -> None:
    """Fails when the 400 of a call that names a namespace and no org repeats a namespace
    that cannot be listed, or changes a byte of the text for one that can."""
    name = _NAMES[name_id]
    env.sign_in("every-org")
    refused = env.wired.post(env.ops["read"], {"namespace": name})
    assert refused.status_code == 400
    detail = refused.json()["detail"]
    assert detail["code"] == "IDENTITY_INCOMPLETE"
    shown = NAME_NOT_SHOWN if name_id == "long" else repr(name)
    assert detail["message"] == (
        f"test.refusal_read names namespace {shown} but no org, and the token has no "
        "single org to take it from; put `org` in the request"
    )
    if name_id == "long":
        assert len(refused.content) < 2_000


@pytest.mark.parametrize("name_id", ["plain", "long"])
def test_a_rate_limit_message_names_the_scope_within_the_bound(env: _Env, name_id: str) -> None:
    """Fails when a rate-limit refusal repeats a namespace or an org that cannot be
    listed, or changes a byte of the text for one that can."""
    name, op = _NAMES[name_id], env.ops["read"]
    shown = NAME_NOT_SHOWN if name_id == "long" else repr(name)
    by_namespace = gates.Target(
        org=ORG, namespace=name, named_namespace=name, register_namespace=name
    )
    by_org = gates.Target(org=name, namespace=None, named_namespace=None, register_namespace=None)
    assert (
        gates.rate_limited_message(op, by_namespace)
        == f"namespace {shown} exceeded test.refusal_read rate limit"
    )
    assert (
        gates.rate_limited_message(op, by_org)
        == f"org {shown} exceeded test.refusal_read rate limit"
    )


# ------------------------------------------------------------------ the history policy


@pytest.mark.parametrize("name_id", ["line-break", "long"])
def test_a_policy_refusal_names_the_scope_quoted_or_not_shown(
    env: _Env, monkeypatch: pytest.MonkeyPatch, name_id: str
) -> None:
    """Fails when the refusal of a write a history rule blocks names the scope bare or
    repeats one that cannot be listed."""
    name = _NAMES[name_id]
    rule = SimpleNamespace(enabled=True, applies_to=lambda _op: True)
    decision = policy_rules.PolicyDecision(
        decision="deny", determining_rules=["cap"], errors=[], verdicts=[], enforcing_rules=["cap"]
    )

    async def _rules(_org: str, _ns: str, **_k: Any) -> list[Any]:
        return [rule]

    async def _evaluate(*_a: Any, **_k: Any) -> policy_rules.PolicyDecision:
        return decision

    monkeypatch.setattr(policy_gate, "_mode", lambda: "enforce")
    monkeypatch.setattr(policy_gate._policy, "rules_for", _rules)
    monkeypatch.setattr(policy_gate._policy, "evaluate", _evaluate)
    with pytest.raises(policy_gate.PolicyForbiddenError) as refused:
        asyncio.run(
            policy_gate.gate(env.ops["write"], {"org": ORG, "namespace": name}, {}, ch=object())
        )
    message = str(refused.value)
    assert message == f"test.refusal_write denied by policy cap on {quoted_scope(ORG, name)}"
    assert message.isprintable()
    if name_id == "line-break":
        assert message.endswith("on 'o/a\\nb'")


# ------------------------------------------------------------------ every other gate text

_BREAK = _NAMES["line-break"]


def _raised(check: Any) -> str:
    with pytest.raises(PermissionError) as refused:
        asyncio.run(check)
    assert not isinstance(refused.value, IdentityIncompleteError)
    return str(refused.value)


def _scoped(role: str = "viewer", **claims: Any) -> AuthInfo:
    return AuthInfo(
        subject="sa:bot",
        org=ORG,
        namespaces=(_BREAK,),
        roles=(),
        is_service_account=True,
        ns_roles=((_BREAK, role),),
        **claims,
    )


def _granted(monkeypatch: pytest.MonkeyPatch, role: Role) -> None:
    """The subject holds `role` on every namespace through a live grant."""

    async def _grant(_org: str, _ns: str, _subject: str) -> Role:
        return role

    monkeypatch.setattr(authz, "_lookup_grant", _grant)


def test_a_grant_below_the_role_names_the_scope_quoted(
    plane: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the refusal of a grant below the op's role names the scope bare."""
    _granted(monkeypatch, Role.VIEWER)
    message = _raised(
        authz.check_authorized(_token("uncovered"), Role.WRITER, org=ORG, namespace=_BREAK)
    )
    assert f"has VIEWER on {quoted_scope(ORG, _BREAK)} through a grant" in message
    assert message.isprintable()


def test_a_delegated_token_below_the_role_names_the_scope_quoted(
    plane: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the refusal of a delegated token whose creator's grant is below the op's
    role names the scope bare."""

    async def _creator_stands(*_a: Any, **_k: Any) -> None:
        return None

    async def _viewer(*_a: Any) -> Role:
        return Role.VIEWER

    monkeypatch.setattr(authz, "_creator_grant", _viewer)
    monkeypatch.setattr(authz, "_check_creator", _creator_stands)
    token = AuthInfo(
        subject="sa:bot",
        org=ORG,
        namespaces=(_BREAK,),
        roles=(Role.WRITER,),
        is_service_account=True,
        creator="carol",
    )
    message = _raised(authz.check_authorized(token, Role.WRITER, org=ORG, namespace=_BREAK))
    assert f"holds VIEWER on {quoted_scope(ORG, _BREAK)}, which does not allow" in message
    assert message.isprintable()


def test_a_scoped_token_below_the_role_names_the_scope_quoted(plane: None) -> None:
    """Fails when the refusal of a scoped token whose own role on the namespace is below
    the op's names the scope bare."""
    message = _raised(authz.check_authorized(_scoped(), Role.WRITER, org=ORG, namespace=_BREAK))
    assert f"WRITER required on {quoted_scope(ORG, _BREAK)}; token grants VIEWER" in message
    assert message.isprintable()


def test_a_scoped_token_refused_a_members_write_names_the_scope_quoted(
    plane: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the refusal of a member's own write on a repository, to a scoped token
    whose role there is below the op's, names the scope bare."""
    import server.code.domain.index.repos as repos

    entry = SimpleNamespace(org_readable=False, classification="standard")
    monkeypatch.setattr(repos, "config_entry", lambda _org, _ns: entry)
    message = _raised(
        authz.check_authorized(_scoped(), Role.WRITER, org=ORG, namespace=_BREAK, member_write=True)
    )
    assert f"WRITER required on {quoted_scope(ORG, _BREAK)}; token grants VIEWER there." in message
    assert "This is a repository namespace" in message
    assert message.isprintable()


def test_a_scoped_token_outside_its_write_claim_names_the_scope_quoted(plane: None) -> None:
    """Fails when the refusal of a scoped token whose write claim leaves the namespace out
    names the scope bare."""
    token = _scoped("writer", write_namespaces=("elsewhere",))
    message = _raised(authz.check_authorized(token, Role.WRITER, org=ORG, namespace=_BREAK))
    assert f"WRITER required on {quoted_scope(ORG, _BREAK)}; token grants no write" in message
    assert message.isprintable()


def test_a_capped_claim_names_the_scope_quoted(
    plane: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the refusal of a claim capped at its subject's grant names the scope
    bare."""

    async def _capped(*_a: Any, **_k: Any) -> int:
        return 0

    monkeypatch.setattr(authz, "claim_cap", _capped)
    token = AuthInfo(
        subject="alice",
        org=ORG,
        namespaces=(_BREAK,),
        roles=(Role.WRITER,),
        is_service_account=False,
    )
    message = _raised(authz.check_authorized(token, Role.WRITER, org=ORG, namespace=_BREAK))
    assert f"this token's claim on {quoted_scope(ORG, _BREAK)} goes no further" in message
    assert message.isprintable()


def test_a_namespace_with_no_org_names_the_scope_quoted(plane: None) -> None:
    """Fails when the refusal of a namespace named with no org names the pair bare."""
    message = _raised(
        authz.check_authorized(_token("uncovered"), Role.VIEWER, org=None, namespace=_BREAK)
    )
    assert message == f"principal 'alice' cannot access {quoted_scope(None, _BREAK)}"
    assert message.isprintable()


def test_a_collection_refusal_names_the_scope_quoted(
    plane: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the collection gate names the collection bare."""
    name = f"{sharing.COLLECTION_PREFIX}{_BREAK}"

    async def _no_role(*_a: Any, **_k: Any) -> None:
        return None

    monkeypatch.setattr(sharing, "role", _no_role)
    message = _raised(sharing.check(_token("uncovered"), Role.VIEWER, ORG, name))
    assert f"cannot access the collection {quoted_scope(ORG, name)}" in message
    assert message.isprintable()


def test_a_member_claim_refusal_names_the_scope_quoted(
    plane: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the refusal of a member's write whose claim does not reach the
    repository names the scope bare."""

    async def _refused(*_a: Any, **_k: Any) -> None:
        raise PermissionError("refused")

    async def _member(*_a: Any, **_k: Any) -> bool:
        return True

    monkeypatch.setattr(authz, "check_authorized", _refused)
    monkeypatch.setattr(member_writes, "is_member", _member)
    op = dataclasses.replace(
        probe("memory.set", _Named, _Out, AsyncMock()), required_role=Role.WRITER
    )
    token = AuthInfo(
        subject="alice",
        org=ORG,
        namespaces=("*",),
        roles=(Role.WRITER,),
        is_service_account=False,
        write_namespaces=("elsewhere",),
    )
    message = _raised(member_writes.authorize_op(token, op, org=ORG, namespace=_BREAK))
    assert message.startswith(f"memory.set on {quoted_scope(ORG, _BREAK)}: ")
    assert message.isprintable()


# ------------------------------------------------------------------ logs


@pytest.mark.parametrize("name_id", ["long", "line-break", "control"])
def test_no_log_line_holds_a_refused_scope(
    env: _Env, caplog: pytest.LogCaptureFixture, name_id: str
) -> None:
    """Fails when a refusal logs the scope a request sent: at DEBUG no record of either
    transport holds 16 characters in a row of the name."""
    name = _NAMES[name_id]
    marked = name if len(name) >= 16 else f"{name}-refused-scope-canary"
    with caplog.at_level(logging.DEBUG):
        for kind in sorted(_REFUSALS):
            assert env.refused_over_http(kind, marked).status_code == 403
        assert env.refused_past_the_screen("star-viewer", marked)["isError"] is True
        if name_id != "long":  # over `/mcp` the screen answers a name that cannot be listed
            assert env.refused_over_mcp("star-viewer", marked)["isError"] is True
    assert caplog.records
    for record in caplog.records:
        assert marked[:16] not in record.getMessage(), record.name
        assert "refused-scope-canary" not in record.getMessage(), record.name

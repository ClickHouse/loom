"""The ledger row of a call to an op that names a namespace the gate does not check is
filed in that namespace once the op's handler has admitted the caller on it. Until then
it is filed under no namespace and holds no text-class argument, and so is the row of a
code op that skips the check and names no namespace. The mentor is handed the namespace
the row is filed in, and the namespace rate tier is drawn only for a namespace the gate
authorized.

Two probe ops that declare `namespace` and skip the gate's namespace check run behind the
real router and MCP dispatch (`tests.unit.nesting_transports`): the handler of one calls
the real `authz.row_in_scope` with `files_row`, the handler of the other checks nothing.
The token reads namespace `n` of org `o`, and no namespace is restricted unless a case
says otherwise."""

from __future__ import annotations

import contextvars
import dataclasses
from typing import Any

import pytest
from pydantic import BaseModel

from server.auth import authz
from server.auth.jwt import AuthInfo
from server.core import ratelimit, request_work
from server.insights.app import mentor
from server.observability import event_args
from server.operations import registry
from server.operations.base import Operation, Role
from server.operations.registry import OPERATIONS_BY_NAME
from server.settings import settings
from server.transport import gates
from tests.unit.nesting_transports import Transports, probe, wire
from tests.unit.test_ledger_row_handler_namespace import (
    _authz_without_a_store,
    _Directory,
    _tenant,
    _text_entries,
)

_TEXT = "text-canary"
_DIGEST = f"/{len(_TEXT)}"  # a text-class entry is `sha256:<16 hex>/<length>`

# The code ops that skip the gate's namespace check and declare no `namespace` field.
_CODE_OPS_NAMING_NONE = (
    "code.repo.add",
    "code.repo.remote_branches",
    "code.repo_group.delete",
    "code.repo_group.list",
    "code.repo_group.set",
    "code.session_timeline",
)
# The two of them that take a text-class argument, each with a call that sends it.
_CODE_CALLS_WITH_TEXT: dict[str, tuple[dict[str, Any], str]] = {
    "code.repo_group.set": (
        {"repo_group": "g", "members": ["m", "m2"], "description": _TEXT},
        "description",
    ),
    "code.repo.remote_branches": ({"org": "o", "repo": "r", "query": _TEXT}, "query"),
}


class _Named(BaseModel):
    org: str
    namespace: str
    agent: str = "-"
    description: str = ""


class _Out(BaseModel):
    found: bool = True


def _naming(namespace: str) -> dict[str, Any]:
    return {"org": "o", "namespace": namespace, "agent": "a", "description": _TEXT}


@dataclasses.dataclass
class _Env:
    wired: Transports
    rows: list[Any]
    asked: list[dict[str, Any]]  # the keywords each call asked the mentor with
    checks: Operation  # the handler asks `row_in_scope` for the namespace the call names
    unchecked: Operation  # the handler checks no role on the namespace the call names


@pytest.fixture
def env(monkeypatch: pytest.MonkeyPatch) -> _Env:
    rows: list[Any] = []
    asked: list[dict[str, Any]] = []

    async def _check(inp: Any) -> _Out:
        admitted = await authz.row_in_scope(inp.org, inp.namespace, Role.VIEWER, files_row=True)
        return _Out(found=admitted)

    async def _served(_inp: Any) -> _Out:
        return _Out()

    def _hint(_op: str, _arguments: Any, _result: Any, **kw: Any) -> None:
        asked.append(kw)

    _authz_without_a_store(monkeypatch)
    monkeypatch.setattr(event_args, "directory", lambda: _Directory())
    monkeypatch.setattr(mentor, "call_hint", _hint)
    probes = {
        "checks": probe("test.checks_namespace", _Named, _Out, _check),
        "unchecked": probe("test.checks_nothing", _Named, _Out, _served),
    }
    ops = {k: dataclasses.replace(op, skip_namespace_authz=True) for k, op in probes.items()}
    code_ops = [
        dataclasses.replace(
            OPERATIONS_BY_NAME[name], handler=_served, output_model=_Out, audit=False
        )
        for name in _CODE_CALLS_WITH_TEXT
    ]
    wired = wire(monkeypatch, [*ops.values(), *code_ops], rows)
    for op in ops.values():
        monkeypatch.setitem(registry.OPERATIONS_BY_NAME, op.name, op)
    return _Env(wired=wired, rows=rows, asked=asked, **ops)


def _a_code_namespace(monkeypatch: pytest.MonkeyPatch) -> None:
    """The deployment's code namespace is `codens` of org `o`, set by the operator alone."""
    monkeypatch.setattr(settings, "code_org", "o")
    monkeypatch.setattr(settings, "code_namespace", "codens")
    monkeypatch.setattr(settings, "code_self_service_enabled", False)


def _serve(env: _Env, op: Operation, body: dict[str, Any], transport: str, key: str = "") -> Any:
    """`body` sent to `op` over `transport` and served: the one more row it left."""
    before = len(env.rows)
    if transport == "http":
        assert env.wired.post(op, body, key).status_code == 200
    else:
        assert env.wired.call(op, body, key)["isError"] is False
    (row,) = env.rows[before:]
    assert (row.success, row.transport) == (True, transport)
    return row


def _handed(env: _Env) -> tuple[str, str, str]:
    """The org, namespace and session key the one call since the last read handed the
    mentor."""
    (asked,) = env.asked
    env.asked.clear()
    return asked["org"], asked["namespace"], asked["session_key"]


def _admitted_scope(
    op: Operation, auth: AuthInfo, *, org: str | None = None, namespace: str | None = None
) -> tuple[str, str] | None:
    """The scope the gate admits a call of `op` under, for the org and namespace it names."""

    def request() -> tuple[str, str] | None:
        request_work.begin()
        gates._note_admitted(gates.authz_target(op, org=org, namespace=namespace, auth=auth))
        return request_work.admitted_scope()

    return contextvars.copy_context().run(request)


def test_the_gate_admits_an_op_that_skips_its_namespace_check_under_no_namespace(
    env: _Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The admitted scope names a namespace only where the gate checked the caller's role
    on it. Fails when a call to an op that skips the namespace check is admitted under the
    namespace it names, or a code op of that kind that names none under the deployment's
    code namespace; or when an op the gate checks is admitted under no namespace."""
    _a_code_namespace(monkeypatch)
    alice = env.wired.auth
    assert _admitted_scope(env.unchecked, alice, org="o", namespace="other") == ("o", "-")
    for name in ("code.repos", *_CODE_OPS_NAMING_NONE):
        op = OPERATIONS_BY_NAME[name]
        assert op.skip_namespace_authz, name
        assert _admitted_scope(op, alice) == ("o", "-"), name
    assert _admitted_scope(OPERATIONS_BY_NAME["code.search"], alice) == ("o", "codens")
    assert _admitted_scope(OPERATIONS_BY_NAME["memory.get"], alice, org="o", namespace="n") == (
        "o",
        "n",
    )


@pytest.mark.parametrize("transport", ["http", "mcp"])
def test_a_call_the_handler_admitted_is_filed_in_the_namespace_it_named(
    env: _Env, transport: str
) -> None:
    """Fails when the row of a served call to an op that skips the gate's namespace check,
    whose handler admitted the caller on the namespace the call names, is filed outside
    that namespace or loses the digest of its text; or when the mentor is handed another
    namespace than the row is filed in."""
    row = _serve(env, env.checks, _naming("n"), transport)
    assert (_tenant(row), row.agent) == (("o", "n"), "a")
    assert row.args["description"].startswith("sha256:")
    assert row.args["description"].endswith(_DIGEST)
    assert _handed(env) == ("o", "n", "o/n/a")


def _is_unplaced(row: Any) -> None:
    """The row is under no namespace, with the agent the call sent and no text."""
    assert (_tenant(row), row.agent) == (("o", "-"), "a")
    assert _text_entries(row) == []


@pytest.mark.parametrize("transport", ["http", "mcp"])
def test_a_call_no_check_admitted_names_no_namespace_and_holds_no_text(
    env: _Env, transport: str
) -> None:
    """Fails when the row of a call to an op that skips the gate's namespace check, whose
    handler admitted the caller on no namespace (its check refused, it makes none, or the
    call was answered from a stored result), names a namespace, loses the agent the call
    sent or holds a text-class entry; or when the mentor is handed a namespace for it, or
    a session key that holds the name the call sent."""
    for op, namespace in ((env.checks, "other"), (env.unchecked, "other"), (env.unchecked, "n")):
        _is_unplaced(_serve(env, op, _naming(namespace), transport))
        assert _handed(env) == ("o", "", "o/-/a"), (op.name, namespace)
    # A keyed call is filed where its handler's check placed it, and its replay, which
    # runs no handler, under no namespace.
    first = _serve(env, env.checks, _naming("n"), transport, key=f"key-{transport}")
    assert _tenant(first) == ("o", "n")
    _is_unplaced(_serve(env, env.checks, _naming("n"), transport, key=f"key-{transport}"))


@pytest.mark.parametrize("restricted", [True, False])
@pytest.mark.parametrize("name", sorted(_CODE_CALLS_WITH_TEXT))
def test_a_code_op_that_names_no_namespace_is_filed_under_none_without_text(
    env: _Env, monkeypatch: pytest.MonkeyPatch, name: str, restricted: bool
) -> None:
    """Fails when the row of a code op that skips the gate's namespace check and declares
    no `namespace` field is filed in the deployment's code namespace, or holds its
    text-class argument (`description`, `query`), whether or not that namespace is
    restricted."""
    _a_code_namespace(monkeypatch)
    directory = _Directory(("o", "codens")) if restricted else _Directory()
    monkeypatch.setattr(event_args, "directory", lambda: directory)
    body, text = _CODE_CALLS_WITH_TEXT[name]
    row = _serve(env, OPERATIONS_BY_NAME[name], body, "http")
    assert _tenant(row) == ("o", "-")
    assert text not in row.args
    assert _text_entries(row) == []


@pytest.mark.parametrize("transport", ["http", "mcp"])
def test_a_restricted_namespace_redacts_the_row_filed_in_it_and_no_other(
    env: _Env, monkeypatch: pytest.MonkeyPatch, transport: str
) -> None:
    """Fails when the row of a call the handler admitted into a restricted namespace holds
    a text-class entry, or loses its digest where the namespace is not restricted; or when
    the row of a call no check admitted differs with the classification of the namespace
    the call names."""
    plain = _serve(env, env.checks, _naming("n"), transport)
    assert plain.args["description"].endswith(_DIGEST)
    monkeypatch.setattr(event_args, "directory", lambda: _Directory(("o", "n")))
    redacted = _serve(env, env.checks, _naming("n"), transport)
    assert _tenant(redacted) == ("o", "n")
    assert _text_entries(redacted) == []

    def _filed(row: Any) -> tuple[Any, ...]:
        return row.org, row.namespace, row.agent, row.args

    for op in (env.checks, env.unchecked):
        monkeypatch.setattr(event_args, "directory", lambda: _Directory())
        unclassified = _serve(env, op, _naming("other"), transport)
        monkeypatch.setattr(event_args, "directory", lambda: _Directory(("o", "other")))
        classified = _serve(env, op, _naming("other"), transport)
        _is_unplaced(classified)
        assert _filed(classified) == _filed(unclassified), op.name


@pytest.mark.parametrize("transport", ["http", "mcp"])
def test_both_transports_ask_the_namespace_tier_with_the_target_the_gate_built(
    env: _Env, monkeypatch: pytest.MonkeyPatch, transport: str
) -> None:
    """Fails when a transport asks the namespace rate tier with another target than the
    gate built: for an op that skips the namespace check, one whose authorized namespace
    is None beside the name the call sent."""
    asked: list[gates.Target] = []

    def _tier(_op: Operation, _auth: Any, target: gates.Target, _traffic: str) -> None:
        asked.append(target)

    monkeypatch.setattr(gates, "rate_limit", _tier)
    _serve(env, env.unchecked, _naming("other"), transport)
    (target,) = asked
    assert (target.org, target.namespace, target.named_namespace) == ("o", None, "other")


def test_the_namespace_tier_is_drawn_only_for_a_namespace_the_gate_authorized(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a call to an op that skips the gate's namespace check draws a namespace
    or an actor bucket of the namespace it names, or when its rate refusal names that
    namespace; or when a call to an op the gate checks stops drawing its namespace's
    bucket. A token of every org draws the org's bucket late for such an op, as for a
    call that names no namespace."""
    limiter = ratelimit.Limiter()
    monkeypatch.setattr(ratelimit, "_limiter", limiter)
    monkeypatch.setattr(settings, "ratelimit_actor_fraction", 0.5)  # an actor tier exists
    alice = AuthInfo(
        subject="alice", org="o", namespaces=("n",), roles=(Role.VIEWER,), is_service_account=True
    )
    every_org = dataclasses.replace(alice, org="*", namespaces=("*",))

    async def _served(_inp: Any) -> _Out:
        return _Out()

    skips = dataclasses.replace(
        probe("test.checks_nothing", _Named, _Out, _served), skip_namespace_authz=True
    )
    target = gates.authz_target(skips, org="o", namespace="other", auth=alice)
    assert gates.rate_limit(skips, alice, target, "") is None
    assert (limiter._ns_buckets, limiter._actor_buckets, limiter._org_buckets) == ({}, {}, {})
    message = gates.rate_limited_message(skips, target)
    assert "org 'o'" in message and "other" not in message

    wide = gates.authz_target(skips, org="o", namespace="other", auth=every_org)
    late = gates.rate_limit(skips, every_org, wide, "")
    assert late is not None and late.allowed
    assert (limiter._ns_buckets, limiter._actor_buckets) == ({}, {})
    assert list(limiter._org_buckets) == [("o", "default")]

    get = OPERATIONS_BY_NAME["memory.get"]
    checked = gates.authz_target(get, org="o", namespace="n", auth=alice)
    drawn = gates.rate_limit(get, alice, checked, "")
    assert drawn is not None and drawn.allowed
    assert list(limiter._ns_buckets) == [("o", "n", "memory.read")]
    assert list(limiter._actor_buckets) == [("o", "n", "alice", "memory.read")]
    assert "namespace 'n'" in gates.rate_limited_message(get, checked)

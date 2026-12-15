"""A call's ledger row names the org and namespace the gate admitted the call in. Before
admission it takes an `org` or a `namespace` only where the op's input has the field. An
`agent`, a `user_id` or a `session_id` the op's input has no field for is taken only as a
string of at most 1,024 characters. The trace row of a refused `code.*` call, the rows a
connection files and the key of the mentor hint name what the ledger row names.

The real router, MCP dispatch and role gate run up to stub handlers
(`tests.unit.test_op_transport_contract`), and each row is kept where the ledger delivers
it."""

from __future__ import annotations

import asyncio
import dataclasses
from collections.abc import Iterator
from typing import Any

import pytest

import tests.unit.test_op_transport_contract as contract
from server.code.app import common as code_common
from server.core import request_work
from server.insights.app import mentor
from server.observability import ledger
from server.operations.arguments import known_fields
from server.operations.base import Operation, Role
from server.operations.registry import ALL_OPERATIONS, OPERATIONS_BY_NAME
from server.transport import http as http_mod
from server.transport import mcp_call, mcp_outcome, mcp_primer
from server.transport._common import IDENTITY_FIELDS, ROW_NAME_CHARS

_LABELS = ("agent", "user_id", "session_id")
# What a call sends as a label that its row does not take.
_UNTAKEN: dict[str, Any] = {
    "list": ["text-canary"],
    "object": {"text-canary": 1},
    "number": 7,
    "past-the-bound": "x" * (ROW_NAME_CHARS + 1),
}
_ONE_NAMESPACE = dataclasses.replace(
    contract._principal(Role.VIEWER), subject="reads-n", namespaces=("n",)
)
_ORG_WIDE = dataclasses.replace(
    contract._principal(Role.PLATFORM_ADMIN), subject="org-wide", org="*"
)


@pytest.fixture(scope="module")
def _served() -> Iterator[tuple[contract._Env, list[Any]]]:
    """Every op behind the real router and MCP dispatch, with the transports' own row
    builders and each row appended to a list in place of its delivery."""
    rows: list[Any] = []
    real = http_mod._emit_event, mcp_call._emit_mcp_event, mcp_outcome._emit_mcp_event
    with pytest.MonkeyPatch.context() as mp:
        served = contract._patched_app(mp)
        app_env = next(served)
        mp.setattr(http_mod, "_emit_event", real[0])
        mp.setattr(mcp_call, "_emit_mcp_event", real[1])
        mp.setattr(mcp_outcome, "_emit_mcp_event", real[2])
        mp.setattr(ledger, "_dispatch_event", rows.append)
        mp.setitem(contract._TOKENS, "tok-one-namespace", _ONE_NAMESPACE)
        mp.setitem(contract._TOKENS, "tok-org-wide", _ORG_WIDE)
        yield app_env, rows
        served.close()


@pytest.fixture
def env(_served: tuple[contract._Env, list[Any]]) -> Iterator[tuple[contract._Env, list[Any]]]:
    _served[1].clear()
    yield _served
    _served[1].clear()


def _post(app_env: contract._Env, op: Operation, body: dict[str, Any], token: str) -> Any:
    return contract._post(app_env, op, body, f"Bearer {token}")


def _tenant(row: Any) -> tuple[str, str]:
    return row.org, row.namespace


def _labels(row: Any) -> dict[str, str]:
    return {label: getattr(row, label) for label in _LABELS}


def _of_the_call(row: Any, body: dict[str, Any]) -> list[str]:
    """The entries of a row's `args` that come from `body`: its digest and its keys."""
    return sorted(key for key in row.args if key == "_sha256" or key in body)


@pytest.mark.parametrize("name", ["erasure.status", "memory.cross_promote", "memory.copy_to"])
def test_a_served_call_is_filed_in_the_org_it_was_admitted_in(
    env: tuple[contract._Env, list[Any]], name: str
) -> None:
    """Fails when the row of a served call to an op whose input has no `org` field is
    filed in an org or a namespace its body carries: the gate admitted the call in the
    token's org, and the row names that org, no namespace and the token's subject."""
    app_env, rows = env
    op = OPERATIONS_BY_NAME[name]
    assert not {"org", "namespace"} & set(op.input_model.model_fields)
    body = {**contract._body(op), "org": contract.ORG, "namespace": contract.NAMESPACE}
    assert _post(app_env, op, body, "tok-rival").status_code == 200
    (row,) = rows
    assert _tenant(row) == ("rival", "-")
    assert (row.subject, row.success) == ("rival-admin", True)


def test_a_call_by_a_token_of_every_org_is_filed_in_the_org_it_was_admitted_in(
    env: tuple[contract._Env, list[Any]],
) -> None:
    """Fails when the row of a served call by a token of every org (`*`), to an op whose
    input has no `org` field, is filed in the org its body carries: the gate admitted the
    call in no org, and the row names none and keeps the call's agent, user and key."""
    app_env, rows = env
    op = OPERATIONS_BY_NAME["memory.copy_to"]
    body = {
        **contract._body(op),
        "org": contract.ORG,
        "namespace": contract.NAMESPACE,
        "agent": "a",
        "user_id": "u",
    }
    assert _post(app_env, op, body, "tok-org-wide").status_code == 200
    (row,) = rows
    assert _tenant(row) == ("-", "-")
    assert (row.agent, row.user_id, row.subject) == ("a", "u", "org-wide")
    assert row.memory_key == body["memory_key"] != ""


@pytest.mark.parametrize("transport", ["http", "mcp"])
@pytest.mark.parametrize("outcome", ["served", "refused"])
def test_a_namespace_the_input_has_no_field_for_names_nothing_on_the_row(
    env: tuple[contract._Env, list[Any]], outcome: str, transport: str
) -> None:
    """Fails when the row of a call to an op whose input has no `namespace` field is
    filed under a namespace its body carries, served or refused at validation: over HTTP
    by a viewer of one namespace that carries another, over MCP by an org admin that
    carries one it reads."""
    app_env, rows = env
    op = OPERATIONS_BY_NAME["help.search"]
    assert "namespace" not in op.input_model.model_fields
    body = {**contract._body(op), "namespace": "other" if transport == "http" else "team"}
    if outcome == "refused":
        body["query"] = ""
    if transport == "http":
        answered = _post(app_env, op, body, "tok-one-namespace").status_code
        assert answered == (200 if outcome == "served" else 422)
    else:
        result = contract._mcp(op, body, Role.ORG_ADMIN)["result"]
        assert result["isError"] is (outcome == "refused")
    (row,) = rows
    assert row.success is (outcome == "served")
    assert _tenant(row) == (contract.ORG, "-")


@pytest.mark.parametrize("transport", ["http", "mcp"])
def test_a_label_the_input_has_no_field_for_is_filed_as_a_string_within_its_bound(
    env: tuple[contract._Env, list[Any]], transport: str
) -> None:
    """Fails when a served call's row holds the text of a list, an object or a number, or
    a string of 1,025 characters, sent as an `agent`, a `user_id` or a `session_id` the
    op's input has no field for, or keeps the call's arguments beside a label it does not
    take, or drops a label that is a string of at most 1,024 characters."""
    app_env, rows = env
    op = OPERATIONS_BY_NAME["help.search"]
    assert not set(_LABELS) & set(op.input_model.model_fields)

    def _row_of(body: dict[str, Any]) -> Any:
        rows.clear()
        if transport == "http":
            assert _post(app_env, op, body, "tok-viewer").status_code == 200
        else:
            assert contract._mcp(op, body, Role.VIEWER)["result"]["isError"] is False
        (row,) = rows
        assert row.success is True
        return row

    sent = {"agent": "a", "user_id": "u", "session_id": "s" * ROW_NAME_CHARS}
    body = {**contract._body(op), **sent}
    row = _row_of(body)
    assert _labels(row) == sent
    assert _of_the_call(row, contract._body(op)) == ["_sha256", "query"]
    for label in _LABELS:
        for shape, value in _UNTAKEN.items():
            body = {**contract._body(op), **sent, label: value}
            row = _row_of(body)
            assert _labels(row) == {**sent, label: "-"}, (label, shape)
            assert _of_the_call(row, body) == [], (label, shape)


def test_every_op_files_no_org_or_namespace_its_input_has_no_field_for(
    env: tuple[contract._Env, list[Any]],
) -> None:
    """Fails when any op's served row holds an `org` or a `namespace` its input has no
    field for, or drops an `agent`, a `user_id` or a `session_id` it has no field for
    that is a string within the bound. Every op is called over HTTP at its own role."""
    app_env, rows = env
    failures: list[str] = []
    lacking = dict.fromkeys(IDENTITY_FIELDS, 0)
    for op in ALL_OPERATIONS:
        fields = known_fields(op.input_model, include_forbidden=True)
        assert fields is not None, f"{op.name} keeps extra arguments itself"
        canaries = {k: f"{k}-canary" for k in IDENTITY_FIELDS if k not in fields}
        for field in canaries:
            lacking[field] += 1
        rows.clear()
        answered = _post(
            app_env, op, {**contract._body(op), **canaries}, contract._token(op.required_role)
        )
        if answered.status_code != 200 or len(rows) != 1:
            failures.append(f"{op.name}: answered {answered.status_code}, {len(rows)} row(s)")
            continue
        (row,) = rows
        # An org or a namespace canary on the row, or a label canary missing from it.
        wrong = {
            k: getattr(row, k)
            for k, canary in canaries.items()
            if (getattr(row, k) == canary) is (k in ("org", "namespace"))
        }
        if wrong:
            failures.append(f"{op.name}: {wrong}")
    contract._report(failures)
    # Each field is lacked by some op, so each half of the rule was exercised.
    assert all(lacking.values()), lacking


@pytest.mark.parametrize("transport", ["http", "mcp"])
def test_the_trace_row_of_a_refused_code_call_names_what_its_ledger_row_names(
    env: tuple[contract._Env, list[Any]], monkeypatch: pytest.MonkeyPatch, transport: str
) -> None:
    """Fails when the trace row of a `code.*` call refused at validation names an org, a
    namespace, an agent or a user its ledger row does not name, holds the digest of a
    query the ledger row holds no argument of, or stores as `consumer` a value that is
    no consumer."""
    app_env, rows = env
    traced: list[dict[str, Any]] = []
    monkeypatch.setattr(code_common, "schedule_code_trace", lambda **kw: traced.append(kw))
    op = OPERATIONS_BY_NAME["code.search"]
    plain = {**contract._body(op), "agent": "a", "user_id": "u"}
    assert plain["query"]

    def refuse(body: dict[str, Any]) -> tuple[Any, dict[str, Any]]:
        """The ledger row and the trace row `body` leaves with a `top_k` of the wrong type."""
        rows.clear()
        traced.clear()
        call = {**body, "top_k": "many"}
        if transport == "http":
            assert _post(app_env, op, call, "tok-viewer").status_code == 422
        else:
            assert contract._mcp(op, call, Role.VIEWER)["result"]["isError"] is True
        (row,) = rows
        assert (row.success, row.error_code) == (False, "VALIDATION_FAILED")
        (trace,) = traced
        return row, trace

    def _names(trace: dict[str, Any]) -> tuple[str, str, str, str]:
        return trace["org"], trace["ns"], trace["agent"], trace["user_id"]

    # A label and a consumer the ledger row does not take.
    row, trace = refuse({**plain, "agent": "a" * 2000, "user_id": 7, "consumer": ["c"]})
    assert _names(trace) == (row.org, row.namespace, row.agent, row.user_id)
    assert _names(trace) == (contract.ORG, contract.NAMESPACE, "-", "-")
    assert (trace["consumer"], trace["query"], trace["args"]) == ("", "", {})

    # A namespace past its bound.
    row, trace = refuse({**plain, "namespace": "n" * 150})
    assert _names(trace) == (row.org, row.namespace, row.agent, row.user_id)
    assert _names(trace) == (contract.ORG, "-", "a", "u")
    assert trace["query"] == ""

    # Every field within its bound.
    row, trace = refuse({**plain, "consumer": "c"})
    assert _names(trace) == (row.org, row.namespace, row.agent, row.user_id)
    assert _names(trace) == (contract.ORG, contract.NAMESPACE, "a", "u")
    assert trace["consumer"] == "c" and trace["query"].startswith("sha256:")

    # No org: the token's.
    row, trace = refuse({k: v for k, v in plain.items() if k != "org"})
    assert trace["org"] == row.org == contract.ORG


@pytest.mark.parametrize("row_of", ["mcp.initialize", "loom_activate"])
def test_a_connection_row_is_filed_under_the_connections_defaults(
    env: tuple[contract._Env, list[Any]], monkeypatch: pytest.MonkeyPatch, row_of: str
) -> None:
    """Fails when a row the MCP transport files for a connection names another org,
    namespace or agent than the connection's defaults (the scope an earlier call of its
    batch was admitted in is one), or holds the text of an agent default that is no
    string or is longer than 1,024 characters."""
    _, rows = env
    defaults: dict[str, Any] = {"org": "o", "namespace": "n", "agent": "a"}

    async def _defaults(*_a: Any, **_k: Any) -> dict[str, Any]:
        return defaults

    async def _primer(*_a: Any, **_k: Any) -> str:
        return "primer"

    monkeypatch.setattr(mcp_primer, "_caller_defaults", _defaults)
    monkeypatch.setattr(mcp_primer, "_loom_primer_text", _primer)

    async def _after_an_admitted_call() -> None:
        request_work.begin().admitted = ("earlier-org", "earlier-namespace")
        if row_of == "mcp.initialize":
            await mcp_primer._emit_initialize_event(None, "client")
        else:
            await mcp_primer._render_primer_and_emit(None, "client", row_of)

    def _row() -> Any:
        rows.clear()
        asyncio.run(_after_an_admitted_call())
        (row,) = rows
        assert (row.operation, row.success) == (row_of, True)
        return row

    row = _row()
    assert (row.org, row.namespace, row.agent) == ("o", "n", "a")
    for agent in (["text-canary"], 7, "a" * (ROW_NAME_CHARS + 1)):
        defaults["agent"] = agent
        row = _row()
        assert (row.org, row.namespace, row.agent) == ("o", "n", "-")


@pytest.mark.parametrize("transport", ["http", "mcp"])
def test_the_mentor_hint_is_keyed_on_the_rows_tenant_and_agent(
    env: tuple[contract._Env, list[Any]], monkeypatch: pytest.MonkeyPatch, transport: str
) -> None:
    """Fails when the mentor hint of a call to an op whose input has no `namespace` field
    is keyed on a namespace its body carries, or on another agent than its ledger row
    names: the key is the row's org, no namespace and the row's agent."""
    app_env, rows = env
    op = OPERATIONS_BY_NAME["memory.update_by_id"]
    assert "namespace" not in op.input_model.model_fields
    keyed: list[tuple[str, str, str]] = []

    def _hint(*_a: Any, org: str, namespace: str, agent: str, **_k: Any) -> None:
        keyed.append((org, namespace, agent))

    monkeypatch.setattr(mentor, "call_hint", _hint)
    body = {**contract._body(op), "namespace": contract.NAMESPACE, "agent": "a"}
    if transport == "http":
        assert _post(app_env, op, body, contract._token(op.required_role)).status_code == 200
    else:
        assert contract._mcp(op, body, op.required_role)["result"]["isError"] is False
    (row,) = rows
    assert _tenant(row) == (contract.ORG, "-")
    assert keyed == [(row.org, "", row.agent)]
    assert row.agent == "a"

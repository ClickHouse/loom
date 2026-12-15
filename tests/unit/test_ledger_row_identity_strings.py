"""The ledger row of a call that did not succeed takes an identity field and a memory key
only as the string the call sent, and only up to the field's bound: a list, an object, a
number or a longer string in one of them leaves the column unset, on both transports, and
the call is answered as before."""

from __future__ import annotations

import asyncio
import json
from typing import Any

import pytest
from fastapi import Request, Response
from pydantic import BaseModel

from server.core import request_work
from server.core.cell import ORG_MAX_BYTES
from server.core.errors import register_exception_handler
from server.core.naming import NAMESPACE_MAX_LEN
from server.observability import events
from server.operations import registry
from server.transport import http, mcp_call
from server.transport._common import ROW_NAME_CHARS, ledger_identity, request_identity
from server.transport.mcp_ledger import one_refusal_row_each
from tests.unit.nesting_transports import IDENT, probe, wire

_NOT_A_STRING: dict[str, Any] = {
    "list": ["text-canary"],
    "object": {"text-canary": 1},
    "number": 7,
}
_COLUMNS = ("org", "namespace", "agent", "user_id", "session_id", "memory_key")
_LONG = "x" * 100_000
_FILED = {"org": "o", "namespace": "n", "agent": "a", "user_id": "-", "session_id": "-"}


class _Keyed(BaseModel):
    org: str
    namespace: str
    agent: str = "-"
    user_id: str = "-"
    session_id: str = "-"
    memory_key: str = ""


class _Needs(_Keyed):
    text: str


class _Tenant(BaseModel):
    org: str
    namespace: str


class _Out(BaseModel):
    ran: bool = True


class _Stopped(BaseException):
    """Ends a call with no answer, as a cancelled request does."""


@pytest.fixture
def env(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    ran: list[str] = []
    rows: list[Any] = []

    async def _run(_inp: Any) -> _Out:
        ran.append("ran")
        return _Out()

    async def _fail(_inp: Any) -> _Out:
        raise RuntimeError("the handler failed")

    async def _stop(_inp: Any) -> _Out:
        assert request_work.mark_mirrored()
        raise _Stopped

    op = probe("test.row_identity", _Keyed, _Out, _run)
    needs = probe("test.row_identity_needs", _Needs, _Out, _run)
    fails = probe("test.row_identity_fails", _Tenant, _Out, _fail)
    stops = probe("test.row_identity_stops", _Tenant, _Out, _stop)
    wired = wire(monkeypatch, [op, needs, fails, stops], rows)
    register_exception_handler(wired.app)
    for served in (op, needs, fails, stops):
        monkeypatch.setitem(registry.OPERATIONS_BY_NAME, served.name, served)
    return {
        "op": op,
        "needs": needs,
        "fails": fails,
        "stops": stops,
        "ran": ran,
        "rows": rows,
        "wired": wired,
    }


def _columns(row: Any) -> dict[str, str]:
    return {column: getattr(row, column) for column in _COLUMNS}


@pytest.mark.parametrize("shape", sorted(_NOT_A_STRING))
@pytest.mark.parametrize("field", ["namespace", "agent", "user_id", "session_id", "memory_key"])
def test_the_row_of_a_refusal_over_http_holds_no_text_of_a_field_that_is_no_string(
    env: dict[str, Any], field: str, shape: str
) -> None:
    """Fails when the row of a validation refusal stores the text of a list, an object or
    a number sent as an identity field or as `memory_key`: that column is unset, the
    other columns are the call's, and the answer is the 422 that names the field."""
    op, wired, rows = env["op"], env["wired"], env["rows"]
    refused = wired.post(op, {**IDENT, "memory_key": "k", field: _NOT_A_STRING[shape]})
    assert refused.status_code == 422
    detail = refused.json()["detail"]
    assert detail["code"] == "VALIDATION_FAILED"
    assert [error["loc"] for error in detail["errors"]] == [[field]]
    (row,) = rows
    assert (row.success, row.error_code) == (False, "VALIDATION_FAILED")
    filed = {"org": "o", "namespace": "n", "agent": "a", "user_id": "-", "session_id": "-"}
    unset = "" if field == "memory_key" else "-"
    assert _columns(row) == {**filed, "memory_key": "k", field: unset}
    assert env["ran"] == []


@pytest.mark.parametrize("shape", sorted(_NOT_A_STRING))
@pytest.mark.parametrize("field", ["agent", "user_id", "session_id"])
def test_the_row_of_a_refusal_over_mcp_holds_no_text_of_a_field_that_is_no_string(
    env: dict[str, Any], field: str, shape: str
) -> None:
    """Fails when the row of a validation refusal over MCP stores the text of a list, an
    object or a number sent as an identity field: that column is unset and the answer
    is the tool error that names the field."""
    op, wired, rows = env["op"], env["wired"], env["rows"]
    refused = wired.call(op, {**IDENT, field: _NOT_A_STRING[shape]})
    assert refused["isError"] is True
    told = refused["structuredContent"]
    assert told["code"] == "VALIDATION_FAILED"
    assert [error["loc"] for error in told["errors"]] == [[field]]
    (row,) = rows
    assert (row.success, row.error_code) == (False, "VALIDATION_FAILED")
    filed = {"org": "o", "namespace": "n", "agent": "a", "user_id": "-", "session_id": "-"}
    assert _columns(row) == {**filed, "memory_key": "", field: "-"}
    assert env["ran"] == []


@pytest.mark.parametrize("shape", sorted(_NOT_A_STRING))
@pytest.mark.parametrize(
    ("field", "code"), [("org", "ORG_MISMATCH"), ("namespace", "NAMESPACE_NOT_ACCESSIBLE")]
)
def test_a_tenant_field_that_is_no_string_is_refused_before_validation_over_mcp(
    env: dict[str, Any], field: str, code: str, shape: str
) -> None:
    """Fails when an `org` or a `namespace` that is no string passes the MCP screen, or
    when its row holds the value's text: the row is filed under the token's org with
    no namespace."""
    op, wired, rows = env["op"], env["wired"], env["rows"]
    response = wired.frames(op, {**IDENT, field: _NOT_A_STRING[shape]}, batch=False)
    assert response.status_code == 200, response.text
    assert response.json()["result"]["isError"] is True
    (row,) = rows
    assert (row.success, row.error_code) == (False, code)
    assert (row.org, row.namespace) == ("o", "-")
    assert not [text for text in _columns(row).values() if "canary" in text or text == "7"]
    assert env["ran"] == []


@pytest.mark.parametrize("shape", sorted(_NOT_A_STRING))
def test_an_org_that_is_no_string_is_refused_by_validation_over_http(
    env: dict[str, Any], shape: str
) -> None:
    """Fails when an `org` that is no string is answered otherwise than the 422 that
    names it, or when its row is filed outside the token's org."""
    op, wired, rows = env["op"], env["wired"], env["rows"]
    refused = wired.post(op, {**IDENT, "org": _NOT_A_STRING[shape]})
    assert refused.status_code == 422
    assert [error["loc"] for error in refused.json()["detail"]["errors"]] == [["org"]]
    (row,) = rows
    assert (row.success, row.error_code) == (False, "VALIDATION_FAILED")
    assert (row.org, row.namespace) == ("o", "-")
    assert env["ran"] == []


def test_a_call_whose_fields_are_strings_is_served_and_filed_as_sent(
    env: dict[str, Any],
) -> None:
    """Fails when the identity an authorized call is judged by, or the row it leaves,
    changes for a call whose identity fields and `memory_key` are strings."""
    op, wired, rows = env["op"], env["wired"], env["rows"]
    call = {**IDENT, "user_id": "u", "session_id": "s", "memory_key": "k"}
    assert request_identity(call) == {**IDENT, "user_id": "u", "session_id": "s"}
    assert ledger_identity(call) == request_identity(call)
    assert wired.post(op, call).status_code == 200
    assert wired.call(op, call)["isError"] is False
    over_http, over_mcp = rows
    assert _columns(over_http) == {**call}
    # MCP files no `memory_key` column.
    assert _columns(over_mcp) == {**call, "memory_key": ""}
    assert env["ran"] == ["ran", "ran"]


def test_only_the_row_of_a_call_that_did_not_succeed_leaves_a_field_unset() -> None:
    """Fails when `request_identity`, which HTTP's authorization target reads after
    validation, or the identity a served call is published under, stops giving a
    field's text or a long string whole: only the row of a call that did not succeed
    leaves the field unset."""
    body = {**IDENT, "agent": ["a"], "user_id": 7, "session_id": None}
    as_text = {**IDENT, "agent": "['a']", "user_id": "7", "session_id": "-"}
    assert request_identity(body) == as_text
    assert ledger_identity(body) == as_text
    assert ledger_identity(body, failed=True) == {
        **IDENT,
        "agent": "-",
        "user_id": "-",
        "session_id": "-",
    }
    long = {**IDENT, "agent": _LONG, "user_id": _LONG, "session_id": _LONG}
    assert request_identity(long) == long
    assert ledger_identity(long) == long
    assert ledger_identity(long, failed=True) == {
        **IDENT,
        "agent": "-",
        "user_id": "-",
        "session_id": "-",
    }


@pytest.mark.parametrize("field", ["namespace", "agent", "user_id", "session_id", "memory_key"])
def test_the_row_of_a_refusal_over_http_holds_no_string_past_the_field_bound(
    env: dict[str, Any], field: str
) -> None:
    """Fails when the row of a validation refusal stores an identity field or a
    `memory_key` of 100,000 characters: that column is unset, the other columns are the
    call's, and the answer is the 422 that names the field the call left out."""
    op, wired, rows = env["needs"], env["wired"], env["rows"]
    refused = wired.post(op, {**IDENT, "memory_key": "k", field: _LONG})
    assert refused.status_code == 422
    detail = refused.json()["detail"]
    assert detail["code"] == "VALIDATION_FAILED"
    assert [error["loc"] for error in detail["errors"]] == [["text"]]
    (row,) = rows
    assert (row.success, row.error_code) == (False, "VALIDATION_FAILED")
    unset = "" if field == "memory_key" else "-"
    assert _columns(row) == {**_FILED, "memory_key": "k", field: unset}
    assert env["ran"] == []


@pytest.mark.parametrize("field", ["org", "namespace", "agent", "user_id", "session_id"])
def test_the_row_of_a_refusal_over_mcp_holds_no_string_past_the_field_bound(
    env: dict[str, Any], field: str
) -> None:
    """Fails when the row of a validation refusal over MCP stores an identity field of
    100,000 characters: that column is unset, and an unset org is the token's."""
    op, wired, rows = env["needs"], env["wired"], env["rows"]
    refused = wired.call(op, {**IDENT, field: _LONG})
    assert refused["isError"] is True
    told = refused["structuredContent"]
    assert told["code"] == "VALIDATION_FAILED"
    assert [error["loc"] for error in told["errors"]] == [["text"]]
    (row,) = rows
    assert (row.success, row.error_code) == (False, "VALIDATION_FAILED")
    unset = "o" if field == "org" else "-"
    assert _columns(row) == {**_FILED, "memory_key": "", field: unset}
    assert env["ran"] == []


@pytest.mark.parametrize(
    ("field", "code"), [("org", "ORG_MISMATCH"), ("namespace", "NAMESPACE_NOT_ACCESSIBLE")]
)
def test_a_tenant_field_past_its_bound_is_refused_before_validation_over_mcp(
    env: dict[str, Any], field: str, code: str
) -> None:
    """Fails when an `org` or a `namespace` of 100,000 characters passes the MCP screen,
    or when its row holds it: the row is filed under the token's org with no namespace."""
    op, wired, rows = env["needs"], env["wired"], env["rows"]
    response = wired.frames(op, {**IDENT, field: _LONG}, batch=False)
    assert response.status_code == 200, response.text
    assert response.json()["result"]["isError"] is True
    (row,) = rows
    assert (row.success, row.error_code) == (False, code)
    assert (row.org, row.namespace) == ("o", "-")
    assert _LONG not in _columns(row).values()
    assert env["ran"] == []


def test_an_org_past_its_bound_is_filed_under_the_token_org_over_http(
    env: dict[str, Any],
) -> None:
    """Fails when the row of a validation refusal that names an `org` of 100,000
    characters holds it: the row is filed under the token's org with no namespace."""
    op, wired, rows = env["needs"], env["wired"], env["rows"]
    assert wired.post(op, {**IDENT, "org": _LONG}).status_code == 422
    (row,) = rows
    assert (row.success, row.error_code) == (False, "VALIDATION_FAILED")
    assert _columns(row) == {**_FILED, "namespace": "-", "memory_key": ""}
    assert env["ran"] == []


def test_the_row_of_a_call_whose_handler_failed_is_filed_as_a_refusal_is(
    env: dict[str, Any],
) -> None:
    """Fails when the row of a call that ran and failed stores the text of a number, or a
    string of 100,000 characters, sent as an identity field or as `memory_key` that
    the op does not read: each such column is unset, on both transports."""
    op, wired, rows = env["fails"], env["wired"], env["rows"]
    call = {**IDENT, "user_id": 7, "session_id": _LONG, "memory_key": _LONG}
    assert wired.post(op, call).status_code == 500
    assert "error" in wired.frames(op, call, batch=False).json()
    assert len(rows) == 2
    for row in rows:
        assert (row.success, row.error_code) == (False, "INTERNAL_ERROR")
        assert _columns(row) == {**_FILED, "memory_key": ""}


async def _endpoint(op: Any, body: dict[str, Any]) -> Any:
    """`POST /v1/{op}` as the router calls its endpoint, so what ends the call reaches
    the test as it is."""
    scope = {
        "type": "http",
        "method": "POST",
        "path": f"/v1/{op.name}",
        "headers": [(b"authorization", b"Bearer alice"), (b"content-type", b"application/json")],
        "query_string": b"",
    }

    async def receive() -> dict[str, Any]:
        return {"type": "http.request", "body": json.dumps(body).encode(), "more_body": False}

    return await http._make_endpoint(op)(Request(scope, receive), Response())


@pytest.mark.parametrize("transport", ["http", "mcp"])
def test_the_row_of_an_interrupted_call_is_filed_as_a_refusal_is(
    env: dict[str, Any], transport: str
) -> None:
    """Fails when the row of a marked call that ends with no answer stores the text of a
    number, or a string of 100,000 characters, sent as an identity field the op does
    not read: each such column is unset, on both transports."""
    op, wired, rows = env["stops"], env["wired"], env["rows"]
    call = {**IDENT, "user_id": 7, "session_id": _LONG}
    with pytest.raises(_Stopped):
        if transport == "http":
            asyncio.run(_endpoint(op, call))
        else:
            wired.call(op, call)
    (row,) = rows
    assert (row.success, row.error_code) == (False, "REQUEST_INTERRUPTED")
    assert row.transport == transport
    assert _columns(row) == {**_FILED, "memory_key": ""}


@pytest.mark.parametrize("unheld", [(_LONG, "y" * 100_000), (["text-canary"], {"b": 1}, 7)])
def test_a_batch_writes_one_refusal_row_for_every_org_its_rows_are_filed_under(
    env: dict[str, Any], monkeypatch: pytest.MonkeyPatch, unheld: tuple[Any, ...]
) -> None:
    """Fails when a batch whose entries are refused with one code writes a row for each
    `org` the row does not hold (a string past the bound, a list, an object, a number):
    those rows are filed under one org, so the batch writes one of them, and it still
    writes one row for each org an entry names within the bound."""
    op, rows = env["op"], env["rows"]

    class _Emitter:  # takes the count of rows not repeated, in place of the process's emitter
        batch_repeats = 0

    monkeypatch.setattr(events, "get_emitter", _Emitter)
    with one_refusal_row_each():
        wrote = [
            mcp_call._emit_refused(
                op.name, {**IDENT, "org": org}, error_code="VALIDATION_FAILED", request_id="r"
            )
            for org in (*unheld, "o1", "o2", "o1")
        ]
    assert wrote == [True, *[False] * (len(unheld) - 1), True, True, False]
    assert [row.org for row in rows] == ["-", "o1", "o2"]


@pytest.mark.parametrize(
    ("field", "fits", "longer"),
    [
        ("org", "é" * (ORG_MAX_BYTES // 2), "é" * (ORG_MAX_BYTES // 2) + "x"),
        ("namespace", "n" * NAMESPACE_MAX_LEN, "n" * (NAMESPACE_MAX_LEN + 1)),
        ("agent", "é" * ROW_NAME_CHARS, "é" * (ROW_NAME_CHARS + 1)),
        ("user_id", "u" * ROW_NAME_CHARS, "u" * (ROW_NAME_CHARS + 1)),
        ("session_id", "s" * ROW_NAME_CHARS, "s" * (ROW_NAME_CHARS + 1)),
    ],
)
def test_a_field_at_its_bound_is_filed_and_one_past_it_is_unset(
    field: str, fits: str, longer: str
) -> None:
    """Fails when the row of a call that did not succeed drops an identity field at its
    bound (an org's 2,048 bytes, a namespace's 128 characters, 1,024 characters for the
    rest) or keeps one past it."""
    assert ledger_identity({**IDENT, field: fits}, failed=True) == {**_FILED, field: fits}
    assert ledger_identity({**IDENT, field: longer}, failed=True) == {**_FILED, field: "-"}


def test_a_memory_key_at_its_bound_is_filed_and_one_past_it_is_unset(
    env: dict[str, Any],
) -> None:
    """Fails when the row of a refusal drops a `memory_key` of 1,024 characters or keeps
    one of 1,025, or when the row of a served call stops holding the key it was sent."""
    op, needs, wired, rows = env["op"], env["needs"], env["wired"], env["rows"]
    fits, longer = "k" * ROW_NAME_CHARS, "k" * (ROW_NAME_CHARS + 1)
    assert wired.post(needs, {**IDENT, "memory_key": fits}).status_code == 422
    assert wired.post(needs, {**IDENT, "memory_key": longer}).status_code == 422
    assert wired.post(op, {**IDENT, "memory_key": longer}).status_code == 200
    assert [row.memory_key for row in rows] == [fits, "", longer]

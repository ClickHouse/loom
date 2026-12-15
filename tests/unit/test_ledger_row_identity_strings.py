"""The ledger row of a refused call takes an identity field and a memory key only as the
string the call sent: a list, an object or a number in one of them leaves the column
unset, on both transports, and the call is answered as before."""

from __future__ import annotations

from typing import Any

import pytest
from pydantic import BaseModel

from server.core.errors import register_exception_handler
from server.operations import registry
from server.transport._common import ledger_identity, request_identity
from tests.unit.nesting_transports import IDENT, probe, wire

_NOT_A_STRING: dict[str, Any] = {
    "list": ["text-canary"],
    "object": {"text-canary": 1},
    "number": 7,
}
_COLUMNS = ("org", "namespace", "agent", "user_id", "session_id", "memory_key")


class _Keyed(BaseModel):
    org: str
    namespace: str
    agent: str = "-"
    user_id: str = "-"
    session_id: str = "-"
    memory_key: str = ""


class _Out(BaseModel):
    ran: bool = True


@pytest.fixture
def env(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    ran: list[str] = []
    rows: list[Any] = []

    async def _run(_inp: Any) -> _Out:
        ran.append("ran")
        return _Out()

    op = probe("test.row_identity", _Keyed, _Out, _run)
    wired = wire(monkeypatch, [op], rows)
    register_exception_handler(wired.app)
    monkeypatch.setitem(registry.OPERATIONS_BY_NAME, op.name, op)
    return {"op": op, "ran": ran, "rows": rows, "wired": wired}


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


def test_only_the_row_of_a_refused_call_leaves_a_field_that_is_no_string_unset() -> None:
    """Fails when `request_identity`, which HTTP's authorization target reads after
    validation, or the identity a served call is published under, stops giving a
    field's text: only the row of a refused call leaves the field unset."""
    body = {**IDENT, "agent": ["a"], "user_id": 7, "session_id": None}
    as_text = {**IDENT, "agent": "['a']", "user_id": "7", "session_id": "-"}
    assert request_identity(body) == as_text
    assert ledger_identity(body) == as_text
    assert ledger_identity(body, refused=True) == {
        **IDENT,
        "agent": "-",
        "user_id": "-",
        "session_id": "-",
    }

"""An MCP refusal names the same code HTTP answers for the same bad request.

Claude Code hands the model only an `isError` result's structuredContent, so
the code has to be there for a client to tell a wrong argument from a missing
grant or a missing row. Each case sends one request to both transports: HTTP
answers `detail.code`, MCP answers `structuredContent.code`; an unavailable
backend (503) answers over MCP as a JSON-RPC error whose `data.code` is HTTP's.
A refusal reason's text names the reason and its next step.
"""

from __future__ import annotations

import asyncio
import json
from typing import Any

import pytest

import server.transport.mcp_auth as mcp_auth
import server.transport.mcp_call as mcp_call
from server.core.errors import (
    AudienceRequiredError,
    BackendTimeoutError,
    BackendUnavailableError,
    LoomServerError,
    NotFoundError,
    RunLabelUnavailableError,
    ValidationError,
)
from server.core.refusals import REFUSALS, REFUSALS_BY_REASON, Refusal
from server.settings import settings
from server.transport.mcp_config import TOOL_EXEC_FAILED
from server.transport.mcp_refusals import classify_tool_errors, refusal_result, with_error_detail
from tests.unit.mcp_probe import FLAT_PATH, FLAT_TOOL, PATH, TOOL, serve_probe

CONSENT_LINK = "https://loom.example/consent/abc"


@pytest.fixture
def probe(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    return serve_probe(monkeypatch)


def _codes(
    probe: dict[str, Any], who: str, body: dict[str, Any], *, flat: bool = False
) -> tuple[str, str, Any]:
    path, tool = (FLAT_PATH, FLAT_TOOL) if flat else (PATH, TOOL)
    r = probe["http"].post(path, json=body, headers={"Authorization": f"Bearer {who}"})
    assert r.status_code >= 400, r.text
    http_code = r.json()["detail"]["code"]
    params = {"name": tool, "arguments": dict(body)}
    out = asyncio.run(mcp_call._call_tool(1, params, auth=probe["tokens"][who]))
    res = out["result"]
    assert res["isError"] is True and res["content"][0]["text"]
    return http_code, res["structuredContent"]["code"], res["structuredContent"]


def test_input_validation_is_validation_failed_on_both(probe: dict[str, Any]) -> None:
    http_code, mcp_code, body = _codes(probe, "alice", {"namespace": "team", "limit": "many"})
    assert http_code == mcp_code == "VALIDATION_FAILED"
    # additive: the correction parts are still there
    assert body["op"] == "code.test_refusal_probe" and body["errors"]


def test_a_misspelled_write_argument_is_unknown_argument_on_both(probe: dict[str, Any]) -> None:
    http_code, mcp_code, body = _codes(probe, "alice", {"namespace": "team", "qurey": "x"})
    assert http_code == mcp_code == "UNKNOWN_ARGUMENT"
    assert body["did_you_mean"] == {"qurey": "query"}


def test_a_namespace_without_an_org_is_identity_incomplete_on_both(
    probe: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "code_org", "")
    http_code, mcp_code, _ = _codes(probe, "orgless", {"namespace": "code-x"})
    assert http_code == mcp_code == "IDENTITY_INCOMPLETE"


def test_a_role_refusal_is_auth_insufficient_on_both(
    probe: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.transport import gates

    async def _refuse(*_a: Any, **_k: Any) -> None:
        raise PermissionError("not a member")

    monkeypatch.setattr(gates, "authorize", _refuse)
    body = {"org": "acme", "namespace": "team"}
    http_code, mcp_code, _ = _codes(probe, "intruder", body, flat=True)
    assert http_code == mcp_code == "AUTH_INSUFFICIENT"


def test_a_code_index_role_refusal_is_one_code_with_its_reason_on_both(
    probe: dict[str, Any],
) -> None:
    """A code/tracker op refused by the role gate answers AUTH_INSUFFICIENT on
    both transports, with NO_REPO_ACCESS as the reason and retry false."""
    body = {"org": "acme", "namespace": "team"}
    r = probe["http"].post(PATH, json=body, headers={"Authorization": "Bearer intruder"})
    http_detail = r.json()["detail"]
    http_code, mcp_code, mcp_body = _codes(probe, "intruder", body)
    assert r.status_code == 403 and http_code == mcp_code == "AUTH_INSUFFICIENT"
    for got in (http_detail, mcp_body):
        assert (got["reason"], got["namespace"], got["retry"]) == ("NO_REPO_ACCESS", "team", False)


def test_a_missing_row_is_resource_not_found_on_both(probe: dict[str, Any]) -> None:
    http_code, mcp_code, _ = _codes(
        probe, "alice", {"org": "acme", "namespace": "team", "missing": True}
    )
    assert http_code == mcp_code == NotFoundError.code


def test_an_unknown_tool_is_unknown_op_as_through_loom_op() -> None:
    from server.transport.mcp_op import route

    out = asyncio.run(mcp_call._call_tool(1, {"name": "loom_no_such_tool", "arguments": {}}))
    body = out["result"]["structuredContent"]
    assert body["code"] == "UNKNOWN_OP" and body["tool"] == "loom_no_such_tool"
    req = {"id": 1, "method": "tools/call", "params": {"name": "loom_op", "arguments": {}}}
    req["params"]["arguments"] = {"op": "no.such_op"}
    _, via_op = route(req, toolset=None, auth=None)
    assert via_op is not None and via_op["result"]["structuredContent"]["code"] == body["code"]


def test_a_registry_read_between_gate_and_handler_never_defaults_the_namespace(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The gate found the registry unread and checked the org only; the read that lands
    before the handler runs must not let the handler default to an unchecked namespace."""
    from server.code.app.common import resolve_code_identity
    from server.code.domain.index import repos

    reached: list[str] = []
    defaulted: list[tuple[str, str]] = []

    async def _defaults(inp: Any) -> Any:
        reached.append("handler")
        monkeypatch.setattr(repos, "_registry_loaded", True)  # the read lands meanwhile
        defaulted.append(resolve_code_identity(inp.org, inp.namespace))
        return None

    probe = serve_probe(monkeypatch, handler=_defaults)
    monkeypatch.setattr(settings, "code_self_service_enabled", True)
    monkeypatch.setattr(repos, "_registry_loaded", False)
    r = probe["http"].post(PATH, json={}, headers={"Authorization": "Bearer alice"})
    assert r.status_code == 503, r.text
    monkeypatch.setattr(repos, "_registry_loaded", False)
    out = asyncio.run(
        mcp_call._call_tool(1, {"name": TOOL, "arguments": {}}, auth=probe["tokens"]["alice"])
    )
    # A JSON-RPC error, as for any unavailable backend, with the code HTTP answers.
    assert r.json()["detail"]["code"] == out["error"]["data"]["code"] == "BACKEND_UNAVAILABLE"
    assert reached == ["handler", "handler"] and defaulted == []


OP = "test.refusal_probe"
SCOPE = {"org": "acme", "namespace": "team"}
# A check a tool call makes before its handler: the read it makes, the tool and the
# arguments of the call, the name its answer gives the call and the operation of its
# ledger row (None: a tool that is no op leaves none at the screen).
CHECKS: dict[str, tuple[str, str, dict[str, Any], str, str | None]] = {
    "screen": ("server.transport.mcp_auth._may_read", FLAT_TOOL, SCOPE, OP, OP),
    "screen of no op": (
        "server.transport.mcp_auth._may_read",
        "loom_activate",
        {"namespace": "team"},
        "tools/call",
        None,
    ),
    "primer": (
        "server.transport.mcp_primer._caller_defaults",
        "loom_activate",
        {},
        "loom_activate",
        "loom_activate",
    ),
    "cell": ("server.auth.tenancy.acted_for_and_held", FLAT_TOOL, SCOPE, OP, OP),
    "defaults": ("server.transport.mcp_call._caller_defaults", FLAT_TOOL, SCOPE, OP, OP),
    # The probe's caller has no default namespace, so a search that names an org and no
    # namespace is addressed among that org's namespaces (`_address_away`).
    "search address": (
        "server.auth.fanout.resolve_fanout",
        "loom_search",
        {"org": "acme", "query": "q"},
        "search.query",
        "search.query",
    ),
    "private save": ("server.memory.app.private_notes.address", FLAT_TOOL, SCOPE, OP, OP),
    "branch name": ("server.transport.gates.with_branch_name", FLAT_TOOL, SCOPE, OP, OP),
    "audience": ("server.transport.gates.audience", FLAT_TOOL, SCOPE, OP, OP),
    "gate": ("server.transport.gates.authorize", FLAT_TOOL, SCOPE, OP, OP),
}


def _raised(status: int) -> LoomServerError:
    """What such a read raises: the store down (503), a statement past its deadline (504),
    or a 4xx that no check names an arm for (404)."""
    if status == 503:
        return BackendUnavailableError("the store could not be read", retryable=True)
    if status == 504:
        return BackendTimeoutError("the read ran past its deadline", statement_class="read")
    return NotFoundError("no such row")


def _ledger_rows(monkeypatch: pytest.MonkeyPatch) -> list[Any]:
    """The list MCP's refusal rows land in from here on, as the transport hands them to
    the event writer."""
    from server.observability import ledger
    from server.transport import mcp_tools

    rows: list[Any] = []
    monkeypatch.setattr(mcp_call, "_emit_mcp_event", mcp_tools._emit_mcp_event)
    monkeypatch.setattr(ledger, "_dispatch_event", lambda e: rows.append(e) or True)
    return rows


@pytest.mark.parametrize("status", [503, 504, 404])
@pytest.mark.parametrize("check", list(CHECKS))
def test_an_error_a_check_before_the_handler_raises_is_ledgered_and_answered(
    monkeypatch: pytest.MonkeyPatch, check: str, status: int
) -> None:
    """Fails when an error raised by a read of the screen, the primer, the cell check, the
    caller's defaults, a search's namespaces in the org it names, a private save's address,
    the branch name, the audience or the gate leaves the tool call as a raise, which answers
    the HTTP request with no JSON-RPC frame and loses a batch its other answers: a 5xx is
    the JSON-RPC error a gate's 503 gets, with the error's own status, and a 4xx a tool
    result with its code. Each leaves one row, the server's for a 5xx and the caller's for
    a 4xx."""
    stubbed, tool, arguments, named, ledgered = CHECKS[check]
    raised = _raised(status)

    async def _raise(*_a: Any, **_k: Any) -> Any:
        raise raised

    auth = serve_probe(monkeypatch)["tokens"]["alice"]
    rows = _ledger_rows(monkeypatch)
    if check == "cell":
        monkeypatch.setattr(settings, "cell", "eu-1")
    monkeypatch.setattr(stubbed, _raise)
    params = {"name": tool, "arguments": dict(arguments)}
    if check.startswith("screen"):
        request = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": params}
        out = asyncio.run(mcp_auth._screen_tool_call(request, auth))
    else:
        out = asyncio.run(mcp_call._call_tool(1, params, auth=auth))
    assert out is not None and out["id"] == 1
    by = "server" if status >= 500 else "client"
    want = [] if ledgered is None else [(ledgered, raised.code, by)]
    assert [(e.operation, e.error_code, e.status_class) for e in rows] == want
    if status < 500:
        result = out["result"]
        assert result["isError"] is True, out
        assert result["structuredContent"]["code"] == raised.code
        return
    assert "result" not in out, out
    error = out["error"]
    assert error["code"] == TOOL_EXEC_FAILED
    assert error["message"].startswith(f"{named} did not run. {raised.code}")
    data = error["data"]
    assert (data["code"], data["status"], data["op"]) == (raised.code, status, named)
    # The gate's error names no tool and no request: no handler ran.
    assert "tool" not in data and "request_id" not in data


@pytest.mark.parametrize("status", [503, 404])
def test_a_primer_without_the_profile_that_cannot_be_read_names_the_tool_and_its_own_row(
    monkeypatch: pytest.MonkeyPatch, status: int
) -> None:
    """A `loom_activate` whose primer leaves the caller's profile out is ledgered under a
    name that counts no profile read. Fails when its failed read is ledgered as a read of
    the profile or under another request id than the read's statements carry, or when the
    answer names the row and not the tool the caller called."""
    from server.core.logging_config import request_id_var
    from server.transport.mcp_primer import ACTIVATE_WITHOUT_PROFILE_OP

    raised = _raised(status)
    read_under: list[str | None] = []

    async def _raise(*_a: Any, **_k: Any) -> Any:
        read_under.append(request_id_var.get())
        raise raised

    auth = serve_probe(monkeypatch)["tokens"]["alice"]
    rows = _ledger_rows(monkeypatch)
    monkeypatch.setattr(mcp_call, "profile_withheld", lambda _auth: True)
    monkeypatch.setattr("server.transport.mcp_primer._caller_defaults", _raise)
    out = asyncio.run(mcp_call._call_tool(1, {"name": "loom_activate", "arguments": {}}, auth=auth))
    assert read_under[0]
    assert [(e.operation, e.error_code, e.request_id) for e in rows] == [
        (ACTIVATE_WITHOUT_PROFILE_OP, raised.code, read_under[0])
    ]
    if status < 500:
        assert out["result"]["structuredContent"]["code"] == raised.code
        return
    assert out["error"]["message"].startswith(f"loom_activate did not run. {raised.code}")
    assert out["error"]["data"]["op"] == "loom_activate"


def _refusal(row: Refusal) -> LoomServerError:
    """The error a handler raises for `row`: its code, status and reason, and a value for
    each key the row carries. The code and status are set on the instance: a subclass made
    here would stay among `LoomServerError.__subclasses__()`, which other tests walk."""
    carried = {k: "x" for k in row.carries if k != "next_step"}
    if "consent_link" in row.carries:
        carried["consent_link"] = CONSENT_LINK
    raised = LoomServerError("refused", reason=row.reason, **carried)
    raised.code, raised.status_code = row.code, row.status
    return raised


def _mcp_answer(monkeypatch: pytest.MonkeyPatch, error: Exception) -> dict[str, Any]:
    async def _raise(_inp: Any) -> Any:
        raise error

    probe = serve_probe(monkeypatch, handler=_raise)
    params = {"name": TOOL, "arguments": {"org": "acme", "namespace": "team"}}
    # Classified as the transport answers a call (`server.transport.mcp`).
    called = asyncio.run(mcp_call._call_tool(1, params, auth=probe["tokens"]["alice"]))
    return classify_tool_errors(called)


@pytest.mark.parametrize(
    "row",
    [r for r in REFUSALS if 400 <= r.status < 500 and r.status != 401],
    ids=lambda r: r.reason,
)
def test_each_4xx_refusal_is_a_tool_result_with_its_reason_and_step(
    monkeypatch: pytest.MonkeyPatch, row: Refusal
) -> None:
    res = _mcp_answer(monkeypatch, _refusal(row))["result"]
    text = res["content"][0]["text"]
    assert res["isError"] is True
    assert text.startswith(f"{row.code} ({row.reason}): refused")
    if row.next_step:
        assert f"Next: {row.next_step}" in text
        assert res["structuredContent"]["next_step"] == row.next_step
    else:
        assert "Next:" not in text and "next_step" not in res["structuredContent"]


def test_a_401_refusal_stays_a_transport_error_and_no_part_holds_the_link(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The JSON-RPC error MCP serves for `delegation_required` holds neither the link nor
    the row's step, which shows a link the answer leaves out: its data names a step that
    holds without the link, and its message says the same."""
    row = REFUSALS_BY_REASON["delegation_required"]
    out = _mcp_answer(monkeypatch, _refusal(row))
    assert "result" not in out
    error = out["error"]
    step = "Ask the person the call acts for to consent again, then retry."
    assert {k: v for k, v in error["data"].items() if k != "request_id"} == {
        "code": "AUTH_INVALID",
        "message": "refused",
        "reason": "delegation_required",
        "next_step": step,
        "status": 401,
        "category": "auth",
        "retryable": False,
        "op": PATH.removeprefix("/v1/"),
        "tool": TOOL,
    }
    assert f"AUTH_INVALID (delegation_required): refused Next: {step}" in error["message"]
    assert "consent_link" not in json.dumps(error) and CONSENT_LINK not in json.dumps(error)


def test_a_503_refusal_is_a_transport_error_with_its_reason_and_step(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    row = REFUSALS_BY_REASON["run_label_unavailable"]
    # Raised before any write, so it says itself that a resend can pass.
    error = RunLabelUnavailableError("not recorded", cause="store_unavailable")
    error.extra["retryable"] = True
    out = _mcp_answer(monkeypatch, error)
    data = out["error"]["data"]
    step = "Retry after 5 seconds."
    assert (data["code"], data["reason"], data["next_step"]) == (row.code, row.reason, step)
    assert f"Next: {step}" in out["error"]["message"]
    assert "(retry after" not in out["error"]["message"]
    # A 5xx of a handler that may have written names no retry.
    out = _mcp_answer(monkeypatch, _refusal(row))
    assert out["error"]["data"]["retryable"] is False
    assert "next_step" not in out["error"]["data"]


@pytest.mark.parametrize(
    ("said", "suffix"),
    [
        ({}, True),
        ({"next_step": "Send it again."}, False),
        ({"reason": "rate_limiter_unavailable"}, False),
    ],
    ids=["no step", "its own step", "its reason's step"],
)
def test_a_gate_failure_adds_the_wait_only_where_no_step_says_it(
    said: dict[str, str], suffix: bool
) -> None:
    """Fails when a gate's 503 that names its step, its own or its reason's row, also adds
    the retry hint after it, or when one that names none leaves the wait out."""
    error = BackendUnavailableError("not read", retry_after_s=5)
    error.extra.update(said)
    message = mcp_call.gate_unavailable(1, "memory.set", error)["error"]["message"]
    assert message.endswith(" (retry after 5 s)") is suffix
    assert ("Next:" in message) is not suffix


@pytest.mark.parametrize(
    "error",
    [
        AudienceRequiredError("name an audience", reason="audience_required", field="audience"),
        ValidationError("no such audience", reason="audience_unresolved", field="audience"),
    ],
    ids=lambda e: e.extra["reason"],
)
def test_an_ops_own_step_stands_in_for_its_reasons_row(error: LoomServerError) -> None:
    """Fails when the text of an `assistant.ask` refusal whose reason has a row names the
    row's step beside the assistant's own: the text names one step, the one HTTP's body
    carries."""
    from server.assistant.api.ops import assistant_ask

    assert assistant_ask.error_detail is not None
    row = REFUSALS_BY_REASON[error.extra["reason"]]
    result = refusal_result(error)
    assert f"Next: {row.next_step}" in result["content"][0]["text"]
    resp = {"jsonrpc": "2.0", "id": 1, "result": result}
    out = classify_tool_errors(with_error_detail(resp, assistant_ask.error_detail))["result"]
    text, step = out["content"][0]["text"], out["structuredContent"]["next_step"]
    assert step != row.next_step
    assert row.next_step not in text and "Next:" not in text
    assert text.count(step) == 1 and f"\n{step}\n" in text


def test_an_ops_own_step_stands_in_for_its_reasons_row_in_an_error_message() -> None:
    """Fails when the JSON-RPC error of an `assistant.ask` gate failure whose reason has a
    row names the row's step in its message while its data carries the assistant's."""
    from server.assistant.api.ops import assistant_ask

    assert assistant_ask.error_detail is not None
    error = BackendUnavailableError("not read", retry_after_s=5, reason="rate_limiter_unavailable")
    resp = mcp_call.gate_unavailable(1, assistant_ask.name, error)
    assert "Next:" in resp["error"]["message"]
    out = with_error_detail(resp, assistant_ask.error_detail)["error"]
    message, step = out["message"], out["data"]["next_step"]
    assert "Next:" not in message and message.count(step) == 1
    assert message.endswith(f"\n{step}") and message.startswith("assistant.ask did not run. ")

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

import server.transport.mcp_call as mcp_call
from server.core.errors import (
    AudienceRequiredError,
    BackendUnavailableError,
    LoomServerError,
    NotFoundError,
    RunLabelUnavailableError,
    ValidationError,
)
from server.core.refusals import REFUSALS, REFUSALS_BY_REASON, Refusal
from server.settings import settings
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
    row = REFUSALS_BY_REASON["delegation_required"]
    out = _mcp_answer(monkeypatch, _refusal(row))
    assert "result" not in out
    assert f"({row.reason})" in out["error"]["message"]
    assert CONSENT_LINK not in json.dumps(out["error"])
    assert out["error"]["data"]["next_step"] == row.next_step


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

    row = REFUSALS_BY_REASON[error.extra["reason"]]
    resp = {"jsonrpc": "2.0", "id": 1, "result": refusal_result(error)}
    assert f"Next: {row.next_step}" in resp["result"]["content"][0]["text"]
    out = classify_tool_errors(with_error_detail(resp, assistant_ask.error_detail))["result"]
    text, step = out["content"][0]["text"], out["structuredContent"]["next_step"]
    assert step != row.next_step
    assert row.next_step not in text and "Next:" not in text
    assert text.count(step) == 1 and f"\n{step}\n" in text


def test_an_ops_own_step_stands_in_for_its_reasons_row_in_an_error_message() -> None:
    """Fails when the JSON-RPC error of an `assistant.ask` gate failure whose reason has a
    row names the row's step in its message while its data carries the assistant's."""
    from server.assistant.api.ops import assistant_ask

    error = BackendUnavailableError("not read", retry_after_s=5, reason="rate_limiter_unavailable")
    resp = mcp_call.gate_unavailable(1, assistant_ask.name, error)
    assert "Next:" in resp["error"]["message"]
    out = with_error_detail(resp, assistant_ask.error_detail)["error"]
    message, step = out["message"], out["data"]["next_step"]
    assert "Next:" not in message and message.count(step) == 1
    assert message.endswith(f"\n{step}") and message.startswith("assistant.ask did not run. ")

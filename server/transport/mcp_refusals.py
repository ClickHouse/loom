"""A Loom refusal is a tool result, not a JSON-RPC error.

A handler refuses by raising an HTTP-style error: 423 LOCKED, 409
PINNED_CONFLICT or a task-state code, 403 TASK_SELF_ACCEPT, 422 BLACKLISTED,
404 RESOURCE_NOT_FOUND, 429. As a JSON-RPC error frame (`-32000 "tool
execution failed: 423: {...}"`) such a refusal loses its guidance (who can
act, what to do instead): Codex shows only "tool call failed … Mcp error",
and the ledger would record it as INTERNAL_ERROR.

`refusal_body(e)` classifies: a 4xx other than 401 is a refusal and comes back
as `isError: true` with the structured body. A 401 (the session must
re-authenticate) and a 5xx (the server failed) stay transport errors; one Loom
raised with a code (`server_failure`) keeps its code and retry hint there.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from typing import Any, Final

from server.core.refusals import REFUSALS_BY_REASON, next_step_for

# The step of a refusal whose row carries `consent_link`, which MCP leaves out: the person
# the call acts for gets the link from the client that holds the delegation.
CONSENT_STEP: Final = "Ask the person the call acts for to consent again, then retry."


def refusal_body(e: BaseException) -> dict[str, Any] | None:
    """The structured refusal for a handler's 4xx, or None when `e` is not
    one (a bug, a 5xx, a 401). An error that carries an `mcp_message` answers it in
    place of its message: the sentence that names only the fields MCP lists."""
    from server.core.errors import NOT_REFUSALS, default_code, status_and_detail

    got = status_and_detail(e)
    if got is None:
        return None
    status, detail, headers = got
    if not 400 <= status < 500 or status in NOT_REFUSALS:
        return None
    if isinstance(detail, dict):
        body: dict[str, Any] = dict(detail)
    else:
        body = {"message": str(detail or "")}
    body.setdefault("code", default_code(status))
    body.setdefault("message", "")
    if said := getattr(e, "mcp_message", ""):
        body["message"] = said
    body["status"] = status
    return _with_retry_after(body, headers)


def _with_retry_after(body: dict[str, Any], headers: dict[str, str]) -> dict[str, Any]:
    """`body` with the `Retry-After` header as `retry_after_s`, which MCP has no header for."""
    retry = headers.get("Retry-After") or headers.get("retry-after")
    if retry and "retry_after_s" not in body:
        try:
            body["retry_after_s"] = max(1, int(float(retry)))
        except ValueError:
            pass
    return body


def server_failure(e: BaseException) -> dict[str, Any] | None:
    """A 401 or a 5xx the server raised with a code (a LoomServerError such as OVERLOADED
    or BACKEND_TIMEOUT, or an HTTPException whose detail names one): its wire detail plus
    `status`, the body HTTP answers with, less a `consent_link`: that link goes to the
    person the call acts for, never into a model's context, so a reason whose row carries
    it names `CONSENT_STEP` in place of the row's step, which shows the link. None for
    anything else. It stays a JSON-RPC error, but one that names its code and hint instead
    of reading as an internal error."""
    from server.core.errors import NOT_REFUSALS, status_and_detail

    got = status_and_detail(e)
    if got is None:
        return None
    status, detail, headers = got
    if status < 500 and status not in NOT_REFUSALS:
        return None
    if not isinstance(detail, dict) or not detail.get("code"):
        return None
    body = {k: v for k, v in detail.items() if k != "consent_link"}
    row = REFUSALS_BY_REASON.get(str(body.get("reason") or ""))
    if row is not None and row.code == body.get("code") and "consent_link" in row.carries:
        body["next_step"] = CONSENT_STEP
    return _with_retry_after({**body, "status": status}, headers)


def step_of(body: dict[str, Any]) -> str | dict[str, Any] | None:
    """The next step a refusal names: the body's `next_step`, else its reason's row
    (`server.core.refusals`), else the sentence or the tool call a rendered `next` or
    `instead` names; None when it names none, so a caller adds a retry hint of its own."""
    nxt = body.get("next_step") or next_step_for(body) or body.get("next") or body.get("instead")
    if isinstance(nxt, str) and nxt:
        return nxt
    if isinstance(nxt, dict) and isinstance(nxt.get("tool"), str):
        return nxt
    return None


def refusal_text(body: dict[str, Any]) -> str:
    """One line for the text block: code, reason, message, and the next step
    (`step_of`)."""
    reason = body.get("reason")
    head = (
        f"{body.get('code')} ({reason})" if isinstance(reason, str) and reason else body.get("code")
    )
    line = f"{head}: {body.get('message') or ''}".strip()
    nxt = step_of(body)
    if isinstance(nxt, dict) or (nxt and nxt not in line):
        line += _next_clause(nxt)
    return line


def _next_clause(nxt: str | dict[str, Any]) -> str:
    """The text `refusal_text` ends with for the step `nxt` (`step_of`)."""
    if isinstance(nxt, dict):
        return f" Next: call {nxt['tool']} with {json.dumps(nxt.get('arguments') or {})}"
    return f" Next: {nxt}"


def _rewritten(block: dict[str, Any], rewrite: Callable[[str], str]) -> dict[str, Any]:
    if block.get("type") == "text" and isinstance(block.get("text"), str):
        return {**block, "text": rewrite(block["text"])}
    return block


def classify_tool_errors(resp: dict[str, Any]) -> dict[str, Any]:
    """A `tools/call` answer with the error envelope's `category` and `retryable` on
    its refusal body or its JSON-RPC error data, the fields HTTP's `detail` carries.
    A fault carries its code (`INTERNAL_ERROR` for one Loom does not name)."""
    from server.core.errors import classified

    return _on_refusal(resp, classified, _class_text, message=False)


def _class_text(text: str, _before: dict[str, Any], body: dict[str, Any]) -> str:
    # The text says it too, for a host that shows the model only the text.
    said = "do not retry unchanged"
    if body["retryable"]:
        wait = body.get("retry_after_s")
        said = "retry later" if wait is None else f"retry after {wait} s"
    return f"{text}\n({body['category']}: {said})"


def with_error_detail(
    resp: dict[str, Any], annotate: Callable[[dict[str, Any], int], dict[str, Any]]
) -> dict[str, Any]:
    """`resp` with the op's own fields (`Operation.error_detail`) on its coded refusal
    body or its JSON-RPC error `data`, as HTTP's `detail` carries them. The `next_step`
    they set stands on a line of its own in place of the step each text block, or the
    error's message, named (`_step_text`)."""
    return _on_refusal(resp, annotate, _step_text, message=True)


def _step_text(text: str, before: dict[str, Any], after: dict[str, Any]) -> str:
    """`text` with the op's own step (`after`'s `next_step`) on a line of its own, less the
    step `refusal_text` named from the body `before` the op's fields: the text names one
    step, the one HTTP's body carries."""
    step = after.get("next_step")
    if not isinstance(step, str) or not step:
        return text
    if (named := step_of(before)) is not None:
        text = text.replace(_next_clause(named), "", 1)
    return f"{text}\n{step}"


def _on_refusal(
    resp: dict[str, Any],
    change: Callable[[dict[str, Any], int], dict[str, Any]],
    rewrite: Callable[[str, dict[str, Any], dict[str, Any]], str],
    *,
    message: bool,
) -> dict[str, Any]:
    """`resp` with `change(body, status)` in place of its coded refusal body, and each text
    block rewritten from the body and the changed body (`rewrite(text, body, changed)`);
    or `change(data, status)` in place of its coded JSON-RPC error `data`, and with
    `message` the error's message rewritten the same way. Anything else is returned
    unchanged."""
    result = resp.get("result")
    if isinstance(result, dict) and result.get("isError"):
        body = result.get("structuredContent")
        if not isinstance(body, dict) or not body.get("code"):
            return resp
        changed = change(body, _status_of(body, 0))
        content = [
            _rewritten(c, lambda text: rewrite(text, body, changed))
            for c in result.get("content") or []
        ]
        return {**resp, "result": {**result, "structuredContent": changed, "content": content}}
    error = resp.get("error")
    data = error.get("data") if isinstance(error, dict) else None
    if isinstance(error, dict) and isinstance(data, dict) and data.get("code"):
        changed = change(data, _status_of(data, 500))
        out = {**error, "data": changed}
        if message and isinstance(said := error.get("message"), str):
            out["message"] = rewrite(said, data, changed)
        return {**resp, "error": out}
    return resp


def _status_of(body: dict[str, Any], default: int) -> int:
    status = body.get("status")
    return status if isinstance(status, int) else default


def refusal_result(e: BaseException) -> dict[str, Any]:
    """A 4xx LoomServerError as an MCP `isError` tool result."""
    body = refusal_body(e) or {"code": "BAD_REQUEST", "message": str(e)}
    return {
        "content": [{"type": "text", "text": refusal_text(body)}],
        "isError": True,
        "structuredContent": body,
    }

"""The task plane's free text and objects have caps of their own, below the request body
limit: a brief or an outcome is at most `TASK_OBJECT_MAX_BYTES` of compact JSON in UTF-8,
an accept's `constraints` at most 8,000 characters, and a poster name (an inbox's
`posters`, a policy's `poster`, a task list's `posted_by`, a dev-mode `from_subject`) at
most `POSTER_MAX_CHARS`. Over HTTP an overlong value answers the 422 VALIDATION_FAILED
every other refused field answers, naming the field, and the handler never runs; a value
at the cap is served."""

from __future__ import annotations

import dataclasses
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import ValidationError

from server.operations.registry import OPERATIONS_BY_NAME
from server.settings import settings
from server.tasks.api.models_task import (
    POSTER_MAX_CHARS,
    TASK_OBJECT_MAX_BYTES,
    InboxPayload,
    TaskCreateInput,
    TaskPayload,
)

_CALLER = {"org": "o", "namespace": "n", "agent": "a"}
_BASE: dict[str, dict[str, Any]] = {
    "task.create": {**_CALLER, "inbox": "i", "kind": "k", "title": "t"},
    "task.update": {**_CALLER, "task_id": "t", "if_match_version": 1},
    "task.accept": {**_CALLER, "task_id": "t"},
    "task.complete": {**_CALLER, "task_id": "t", "fence": 1},
    "task.fail": {**_CALLER, "task_id": "t", "fence": 1, "reason": "r"},
    "inbox.register": {**_CALLER, "inbox": "i", "owner_agent": "a"},
    "inbox.policy_set": {**_CALLER, "inbox": "i", "mode": "review"},
    "task.list": {**_CALLER, "inbox": "i"},
    "task.updates": dict(_CALLER),
}
# `{"t":""}` is 8 bytes: the rest of a capped object is the string it holds.
_FRAME = len('{"t":""}')


def _object(text: str) -> dict[str, str]:
    return {"t": text}


def _answer(op_name: str) -> Any:
    out = OPERATIONS_BY_NAME[op_name].output_model
    if op_name == "inbox.register":
        return out.model_construct(inbox=InboxPayload.model_construct(inbox="i"), created=True)
    if op_name == "inbox.policy_set":
        return out.model_construct(policy=None, removed=True)
    if op_name == "task.list":
        return out.model_construct(tasks=[], truncated=False)
    if op_name == "task.updates":
        return out.model_construct(events=[], next_seq=0, waited_ms=0)
    task = TaskPayload.model_construct(task_id="t", status="todo")
    return out.model_construct(task=task, created=True, seq=1)


@pytest.fixture()
def mount(monkeypatch: pytest.MonkeyPatch):
    from server.transport import http as http_mod

    monkeypatch.setattr(settings, "auth_required", False)
    monkeypatch.setattr(type(settings), "auth_actually_required", lambda self: False)
    monkeypatch.setattr(http_mod, "_emit_event", lambda *a, **k: None)
    calls: list[Any] = []

    def _mount(op_name: str) -> TestClient:
        async def _handler(inp: Any) -> Any:
            calls.append(inp)
            return _answer(op_name)

        op = dataclasses.replace(OPERATIONS_BY_NAME[op_name], handler=_handler)
        app = FastAPI()
        app.add_api_route(f"/v1/{op_name}", http_mod._make_endpoint(op), methods=["POST"])
        return TestClient(app)

    return _mount, calls


_FIELDS = pytest.mark.parametrize(
    ("op_name", "field", "at_cap", "over_cap"),
    [
        (
            "task.create",
            "brief",
            _object("x" * (TASK_OBJECT_MAX_BYTES - _FRAME)),
            _object("x" * (TASK_OBJECT_MAX_BYTES - _FRAME + 1)),
        ),
        (
            "task.update",
            "brief",
            _object("x" * (TASK_OBJECT_MAX_BYTES - _FRAME)),
            _object("x" * (TASK_OBJECT_MAX_BYTES - _FRAME + 1)),
        ),
        (
            "task.complete",
            "outcome",
            _object("x" * (TASK_OBJECT_MAX_BYTES - _FRAME)),
            _object("x" * (TASK_OBJECT_MAX_BYTES - _FRAME + 1)),
        ),
        (
            "task.fail",
            "outcome",
            _object("x" * (TASK_OBJECT_MAX_BYTES - _FRAME)),
            _object("x" * (TASK_OBJECT_MAX_BYTES - _FRAME + 1)),
        ),
        (
            # A character of two UTF-8 bytes counts two.
            "task.create",
            "brief",
            _object("é" * ((TASK_OBJECT_MAX_BYTES - _FRAME) // 2)),
            _object("é" * ((TASK_OBJECT_MAX_BYTES - _FRAME) // 2) + "x"),
        ),
        ("task.accept", "constraints", "x" * 8000, "x" * 8001),
        (
            "inbox.register",
            "posters",
            ["sa:bot", "p" * POSTER_MAX_CHARS],
            ["sa:bot", "p" * (POSTER_MAX_CHARS + 1)],
        ),
        ("inbox.policy_set", "poster", "p" * POSTER_MAX_CHARS, "p" * (POSTER_MAX_CHARS + 1)),
        ("task.list", "posted_by", "p" * POSTER_MAX_CHARS, "p" * (POSTER_MAX_CHARS + 1)),
        ("task.create", "from_subject", "p" * POSTER_MAX_CHARS, "p" * (POSTER_MAX_CHARS + 1)),
        ("task.updates", "from_subject", "p" * POSTER_MAX_CHARS, "p" * (POSTER_MAX_CHARS + 1)),
    ],
    ids=[
        "create-brief",
        "update-brief",
        "complete-outcome",
        "fail-outcome",
        "brief-in-utf8-bytes",
        "accept-constraints",
        "register-posters",
        "policy-poster",
        "list-posted-by",
        "create-from-subject",
        "updates-from-subject",
    ],
)


@_FIELDS
def test_a_value_at_the_cap_is_served(
    mount, op_name: str, field: str, at_cap: Any, over_cap: Any
) -> None:
    """Fails when a value exactly at its field's cap is refused, or reaches the handler
    changed."""
    _mount, calls = mount
    r = _mount(op_name).post(f"/v1/{op_name}", json={**_BASE[op_name], field: at_cap})
    assert r.status_code == 200, r.text
    assert len(calls) == 1 and getattr(calls[0], field) == at_cap


@_FIELDS
def test_a_value_over_the_cap_is_refused_as_any_invalid_field(
    mount, op_name: str, field: str, at_cap: Any, over_cap: Any
) -> None:
    """Fails when a value one byte or character over its field's cap is served, reaches
    the handler, or is refused in another shape than a 422 VALIDATION_FAILED naming the
    field."""
    _mount, calls = mount
    r = _mount(op_name).post(f"/v1/{op_name}", json={**_BASE[op_name], field: over_cap})
    assert r.status_code == 422, r.text
    detail = r.json()["detail"]
    assert detail["code"] == "VALIDATION_FAILED"
    assert [e["loc"][0] for e in detail["errors"]] == [field]
    assert calls == [], "the handler never ran"


def test_an_overlong_object_is_refused_with_its_size() -> None:
    """Fails when the refusal of an overlong brief does not say the cap and the size sent,
    which a caller needs to know how much to cut."""
    with pytest.raises(ValidationError) as e:
        TaskCreateInput(
            **_BASE["task.create"], brief=_object("x" * (TASK_OBJECT_MAX_BYTES - _FRAME + 5))
        )
    message = e.value.errors()[0]["msg"]
    assert f"at most {TASK_OBJECT_MAX_BYTES} bytes" in message
    assert str(TASK_OBJECT_MAX_BYTES + 5) in message

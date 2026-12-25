"""A chat answer, whole or streamed, is one `assistant.chat` root over its model turns,
and a refused answer is one root that carries its refusal."""

from __future__ import annotations

from typing import Any

import pytest

from tests.fixtures.span_capture import capture
from tests.unit.test_assistant_authorization import HEADERS, QUESTION, ROUTE
from tests.unit.test_assistant_authorization import client as client
from tests.unit.test_assistant_authorization import world as world


@pytest.mark.parametrize("stream", [False, True])
def test_an_answer_is_one_chat_root_over_its_model_turns(
    monkeypatch: pytest.MonkeyPatch, client: Any, stream: bool
) -> None:
    http, _rows = client
    with capture(monkeypatch, http.app) as cap:
        r = http.post(ROUTE, headers=HEADERS, json={"stream": stream, "messages": QUESTION})
    assert r.status_code == 200, r.text
    (root,) = cap.unit_roots()
    assert (root.name, root.attributes["loom.root"]) == ("assistant.chat", "chat")
    assert root.attributes["loom.call.outcome"] == "success"
    assert root.attributes["loom.operation"] == "assistant.ask"
    assert root.attributes["loom.user_id"] == "alice"
    turns = [s for s in cap.spans() if s.name.startswith("llm.")]
    assert turns and {s.context.trace_id for s in turns} == {root.context.trace_id}
    assert cap.orphans() == []


def test_a_refused_answer_is_one_root_with_its_refusal(
    monkeypatch: pytest.MonkeyPatch, client: Any
) -> None:
    from server.assistant.app import routes

    async def none(*_: Any) -> str:
        return ""

    http, rows = client
    monkeypatch.setattr(routes, "default_namespace", none)
    headers = {"Authorization": HEADERS["Authorization"]}
    with capture(monkeypatch, http.app) as cap:
        r = http.post(ROUTE, headers=headers, json={"messages": QUESTION})
    assert r.status_code == 422
    (root,) = cap.unit_roots()
    assert root.attributes["loom.call.outcome"] == "refusal"
    assert len(rows) == 1 and cap.orphans() == []

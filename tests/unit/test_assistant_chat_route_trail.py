"""The chat route's one ledger row carries its answer's quality trail, whole or streamed:
the checks note it on the request's bag in the route's context, the streamed body reads
on in a task that copies that context, and the row's writer binds the bag again."""

from __future__ import annotations

from typing import Any

import pytest

from server.assistant.app import routes
from server.assistant.domain.trail import TRAIL_KEYS
from server.core import request_work
from server.observability.event_args import request_work_columns
from tests.unit.test_assistant_authorization import HEADERS, QUESTION, ROUTE
from tests.unit.test_assistant_authorization import client as client  # the fixture
from tests.unit.test_assistant_authorization import native_model as native_model  # the fixture
from tests.unit.test_assistant_authorization import world as world  # the fixture


@pytest.mark.parametrize("streamed", [False, True])
def test_each_chat_answer_row_carries_its_trail(
    client: Any, native_model: list[str], monkeypatch: pytest.MonkeyPatch, streamed: bool
) -> None:
    http, _ = client
    rows: list[dict[str, Any]] = []

    def emit(**kw: Any) -> None:
        rows.append({**kw, "args": request_work_columns(request_work.current())})

    monkeypatch.setattr(routes, "emit_agent_event", emit)
    response = http.post(ROUTE, headers=HEADERS, json={"messages": QUESTION, "stream": streamed})
    assert response.status_code == 200
    assert b"Nothing stored in Loom answers this." in response.content
    (row,) = rows
    assert row["success"] and row["op_name"] == "assistant.ask"
    assert {k: row["args"].get(k) for k in TRAIL_KEYS} == {
        "out_support": "none",
        "out_abstain": "true",
        "out_citation_refused": "false",
        "out_words": "6",
        "out_long_sentences": "0",
    }

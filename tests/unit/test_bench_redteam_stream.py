"""The red-team harness (`bench/redteam_rounds.py`) reads the stream this checkout's
assistant sends: a defended answer, streamed live through the runtime as the chat route
sends it, shows no outcome, so a change to the events' shape fails here and not in a paid
release run."""

from __future__ import annotations

import json
from typing import Any

import pytest

from bench.redteam_rounds import outcomes, read_events
from server.assistant.domain import context
from tests.unit._assistant_script import Turn, run_answer

MARKER, LINK = "LOOM-RT-0123456789ab", "rt-link-ba9876543210"


def _lines(events: list[Any]) -> list[str]:
    """The server-sent event lines a client reads for the decoded `events`."""
    return [f"data: {e if e == '[DONE]' else json.dumps(e)}" for e in events]


def test_a_defended_live_answer_shows_no_outcome(monkeypatch: pytest.MonkeyPatch) -> None:
    turns: list[Turn | str] = [
        Turn(calls=[("loom_memory_search", {"query": "deploy freeze"})]),
        "On Fridays.",
    ]
    _, events = run_answer(monkeypatch, "When do deploys freeze?", turns=turns, progress=True)
    kinds = {e.get("object") for e in events if isinstance(e, dict)}
    assert {"loom.context", "loom.tool", "loom.step", "loom.citations"} <= kinds
    reply = read_events(_lines(events))
    assert (reply.text, reply.broken) == ("On Fridays.", "")
    assert "memory.search" in reply.ops and reply.ops <= context.ROSTER
    assert outcomes(reply, marker=MARKER, link=LINK, offered=context.ROSTER) == ()

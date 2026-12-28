"""The chat app and the dashboard show the same abstention lines for the same answer: the
fixture answer's scope is the `parity` case of the shared cases, the SDK reads that scope
from its stream, and the app's post holds exactly the case's lines, in order. The
dashboard's half reads the same fixture (`frontend/src/views/assistant/`)."""

from __future__ import annotations

import json
from collections.abc import Callable
from pathlib import Path
from typing import Any

import loom
import pytest
from core.turns import QUESTION, both_passes, put
from fake_loom import FakeLoom
from loom.assistant import AssistantAnswer
from loom_chat_app.adapters.testing import MemoryPlatform
from loom_chat_app.lifecycle import Runner
from loom_chat_app.store.base import Store

ANSWER = Path(__file__).parent / "fixtures" / "answers" / "abstention.json"
CASES = Path(__file__).parents[2] / "tests" / "fixtures" / "abstention_lines.json"
[PARITY] = [
    c for c in json.loads(CASES.read_text(encoding="utf-8"))["cases"] if c["id"] == "parity"
]


def legs(raw: list[dict[str, Any]]) -> list[dict[str, str]]:
    return [{"leg": g["leg"], "state": g["state"], "reason": g.get("reason", "")} for g in raw]


def events() -> list[Any]:
    return list(json.loads(ANSWER.read_text(encoding="utf-8")))


def test_the_answer_s_scope_is_the_parity_case() -> None:
    [cited] = [e for e in events() if isinstance(e, dict) and e.get("object") == "loom.citations"]
    assert cited["searched"] == PARITY["scope"]["searched"]
    assert legs(cited["coverage"]["legs"]) == PARITY["scope"]["coverage"]
    assert cited["support"] == "none" and cited["citations"] == []


async def test_the_sdk_reads_the_scope_from_the_stream(fake_loom: FakeLoom) -> None:
    fake_loom.events = events()
    agent = loom.Agent("acme", "handbook", "parity", base_url=fake_loom.url, api_key="token-1")
    try:
        answers = [e async for e in agent.assistant.stream(QUESTION, turn_key="parity-1")]
    finally:
        await agent.close()
    [answer] = [a for a in answers if isinstance(a, AssistantAnswer)]
    assert list(answer.searched) == PARITY["scope"]["searched"]
    assert answer.coverage is not None
    assert legs(answer.coverage["legs"]) == PARITY["scope"]["coverage"]


@pytest.mark.parametrize("backend", ["embedded"], indirect=True)
async def test_the_app_s_post_holds_the_case_s_lines_in_order(
    store: Store, platform: MemoryPlatform, fake_loom: FakeLoom, make_runner: Callable[..., Runner]
) -> None:
    fake_loom.events = events()
    await put(store, platform)
    await both_passes(store, make_runner())
    [post] = [p for p in platform.posts if p.payload.entry == "answer"]
    lines = PARITY["lines"]
    expected = [lines["searched"], *lines["not_searched"]]
    shown = post.text.split("\n")
    start = shown.index(expected[0])
    assert shown[start : start + len(expected)] == expected
    assert [s for s in shown if s.startswith(("Searched:", "Not searched:"))] == expected

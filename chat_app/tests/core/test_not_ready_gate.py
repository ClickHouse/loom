"""While a readiness check fails, a question gets the unavailable note with its request
id and never reaches Loom, and an error log names the checks; once they pass, the next
question is answered."""

from __future__ import annotations

import json
from collections.abc import Callable

import pytest
from conftest import READY
from fake_loom import FakeLoom
from loom_chat_app import inventory
from loom_chat_app.adapters.testing import MemoryPlatform
from loom_chat_app.lifecycle import Runner
from loom_chat_app.readiness import Failure, State
from loom_chat_app.store.base import Store

from core.turns import both_passes, put, turn

pytestmark = pytest.mark.parametrize("backend", ["embedded"], indirect=True)

NOT_READY = State(
    0.0,
    (Failure("not_trusted_caller"), Failure("missing_scope", "reactions:write")),
    (),
    ("handbook",),
)


async def test_a_question_while_not_ready_gets_unavailable_and_loom_is_not_asked(
    store: Store,
    platform: MemoryPlatform,
    fake_loom: FakeLoom,
    make_runner: Callable[..., Runner],
    capsys: pytest.CaptureFixture[str],
) -> None:
    now = [NOT_READY]
    runner = make_runner(readiness=lambda: now[0])
    tid = await put(store, platform)
    await both_passes(store, runner)
    refused = await turn(store, tid)
    assert (refused.state, refused.outcome, refused.reason) == (
        "failed",
        "error",
        "not_trusted_caller",
    )
    [note] = platform.posts
    assert note.payload == inventory.render(
        platform, "unavailable", {"request_id": refused.request_id}
    )
    assert refused.request_id in note.text
    assert (fake_loom.requests, fake_loom.who_asked) == ([], [])
    lines = [json.loads(line) for line in capsys.readouterr().err.splitlines()]
    assert [line for line in lines if line["event"] == "not_ready_refusal"] == [
        {
            "level": "error",
            "event": "not_ready_refusal",
            "turn_id": tid,
            "request_id": refused.request_id,
            "checks": ["not_trusted_caller", "missing_scope:reactions:write"],
        }
    ]
    now[0] = READY
    second = await put(store, platform, "m2")
    await both_passes(store, runner)
    answered = await turn(store, second)
    assert (answered.state, answered.outcome) == ("posted", "ok")
    assert fake_loom.requests == [second]

"""While a readiness check fails, a question gets the unavailable note with its request
id and never reaches Loom, and an error log names the checks; once they pass, the next
question is answered. The note comes before the question is read, so a channel's question
the app lacks the scope to read still gets it, and before where the answer goes is
resolved, so in a channel only the asker sees it."""

from __future__ import annotations

import json
from collections.abc import Callable

import pytest
from conftest import READY
from fake_loom import FakeLoom
from loom_chat_app import inventory
from loom_chat_app.adapters.base import MessageRef, PlatformError, Target, ThreadMessage
from loom_chat_app.adapters.testing import MemoryPlatform
from loom_chat_app.lifecycle import Runner
from loom_chat_app.readiness import Failure, State
from loom_chat_app.store.base import Store

from core.turns import both_passes, in_channel, placed, put, turn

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


async def test_a_channel_question_the_app_may_not_read_yet_gets_unavailable(
    store: Store,
    platform: MemoryPlatform,
    fake_loom: FakeLoom,
    make_runner: Callable[..., Runner],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Deployed before the app was installed again from a manifest that adds a history
    # scope: the question cannot be read, and readiness names the scope.
    in_channel(platform, "private")

    async def unreadable(ref: MessageRef) -> ThreadMessage | None:
        raise PlatformError("missing_scope", retryable=False)

    monkeypatch.setattr(platform, "message", unreadable)
    missing = State(0.0, (Failure("missing_scope", "groups:history"),), (), ("handbook",))
    tid = await put(store, platform, conversation="channel-1", thread_key="m1", kind="mention")
    await both_passes(store, make_runner(readiness=lambda: missing))
    refused = await turn(store, tid)
    assert (refused.state, refused.outcome, refused.reason) == (
        "failed",
        "error",
        "missing_scope:groups:history",
    )
    # A private channel's answers go to the asker alone by default: so does the note.
    assert placed(platform) == [("unavailable", Target("channel-1", "m1"), "member-1")]
    assert fake_loom.requests == []

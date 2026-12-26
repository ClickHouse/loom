"""The store holds ids, enums, counts and times, never message text, and keeps them only
so long."""

from __future__ import annotations

from collections.abc import Callable
from datetime import timedelta

import pytest
from conftest import Backend, ask
from fake_loom import FakeLoom
from loom_chat_app import intake
from loom_chat_app.adapters.testing import MemoryPlatform
from loom_chat_app.lifecycle import Runner
from loom_chat_app.store.base import Store, turn_id
from loom_chat_app.store.embedded import iso

# Every column the store has. A new one fails here until it is listed, and it may hold
# an id, an enum, a count, a time or platform ids in `marks`, never text. The delegation
# `value` is a refresh grant or a PKCE verifier, and its `key` names the person by email:
# forget deletes both by the member id beside them.
COLUMNS = {
    "chat_turns": {
        "turn_id",
        "platform",
        "workspace",
        "conversation",
        "thread_key",
        "message_key",
        "requester",
        "event_kind",
        "state",
        "delivery",
        "attempts",
        "posted_at",
        "next_attempt_at",
        "queued_since",
        "lease_holder",
        "lease_until",
        "run_id",
        "request_id",
        "outcome",
        "reason",
        "marks",
        "stop_requested_at",
        "dm_conversation",
        "dm_message_key",
        "created_at",
        "updated_at",
    },
    "chat_feedback_fallback": {"run_id", "voter", "platform", "workspace", "value", "created_at"},
    "chat_delegation": {"platform", "workspace", "requester", "key", "value", "updated_at"},
    "chat_prompts": {"platform", "workspace", "requester", "kind", "target", "sent_at"},
    "chat_app_meta": {"key", "value", "updated_at"},
}
QUESTION = "probe-question-5d1e"
ANSWER = "probe-answer-91ac"


async def feedback(backend: Backend, run_id: str, voter: str, workspace: str, days: float) -> None:
    """A fallback feedback row from `days` ago; no store method writes one yet."""
    if backend.kind == "postgres":
        await backend.pg(
            "INSERT INTO chat_feedback_fallback (run_id, voter, platform, workspace, value, "
            "created_at) "
            "VALUES ($1, $2, 'testing', $3, 'correct', now() - make_interval(days => $4))",
            run_id,
            voter,
            workspace,
            days,
        )
        return
    backend.lite(
        "INSERT INTO chat_feedback_fallback (run_id, voter, platform, workspace, value, "
        "created_at) VALUES (?, ?, 'testing', ?, 'correct', ?)",
        (run_id, voter, workspace, iso(backend.clock() - timedelta(days=days))),
    )


async def put(store: Store, platform: MemoryPlatform, key: str, **kw: str) -> str:
    e = ask(platform, key, **kw)
    await intake.take(e, store, platform, lambda: None)
    return turn_id(e.platform, e.workspace, e.conversation, e.key)


async def test_every_column_is_an_allowed_kind(backend: Backend) -> None:
    assert await backend.columns() == COLUMNS


async def test_no_row_or_log_line_holds_the_question_the_answer_or_the_email(
    store: Store,
    backend: Backend,
    platform: MemoryPlatform,
    fake_loom: FakeLoom,
    make_runner: Callable[..., Runner],
    capsys: pytest.CaptureFixture[str],
) -> None:
    fake_loom.answers[QUESTION] = ANSWER
    runner = make_runner()
    e = ask(platform, "m1", text=QUESTION)
    await intake.take(e, store, platform, lambda: None)
    admitting = await store.pick_stored(runner.holder, 30)
    assert admitting is not None
    await runner.run_turn(admitting)
    answering = await store.pick(runner.holder, 30)
    assert answering is not None
    await runner.run_turn(answering)
    assert [p.text for p in platform.posts] == [ANSWER]
    rows, logs = await backend.dump(), capsys.readouterr().err
    assert "turn_settled" in logs
    # The asker's email goes to Loom with the question and is kept nowhere.
    for probe in (QUESTION, ANSWER, "member-1@example.com"):
        assert probe not in rows
        assert probe not in logs


async def test_the_sweep_deletes_rows_past_the_retention(
    store: Store, backend: Backend, platform: MemoryPlatform
) -> None:
    old, recent = await put(store, platform, "m1"), await put(store, platform, "m2")
    await backend.backdate([old], days=8)
    await backend.backdate([recent], days=1)
    await feedback(backend, "run-1", "member-1", "workspace-1", days=8)
    await feedback(backend, "run-2", "member-1", "workspace-1", days=1)
    assert await store.claim_daily("retention_sweep", "a")
    assert await store.sweep(retention_days=7, batch=1) == (1, 1, 0, 0)
    assert await store.turn(old) is None
    assert await store.turn(recent) is not None
    assert not await store.claim_daily("retention_sweep", "b")


async def test_forget_deletes_one_persons_rows(
    store: Store, backend: Backend, platform: MemoryPlatform
) -> None:
    mine = [
        await put(store, platform, "m1"),
        await put(store, platform, "m2", conversation="channel-2"),
    ]
    theirs = await put(store, platform, "m3", requester="member-2")
    await feedback(backend, "run-1", "member-1", "workspace-1", days=0)
    await feedback(backend, "run-1", "member-2", "workspace-1", days=0)
    assert await store.forget("testing", "member-1", "workspace-other") == (0, 0, 0, 0)
    assert await store.forget("testing", "member-1", "workspace-1") == (2, 1, 0, 0)
    assert [await store.turn(t) for t in mine] == [None, None]
    assert await store.turn(theirs) is not None
    assert await store.forget("testing", "member-2", None) == (1, 1, 0, 0)

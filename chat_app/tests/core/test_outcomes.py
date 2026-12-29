"""Every error Loom answers posts Loom's own next step and never anything else of the
error; the failures that left no answer come back to be asked again."""

from __future__ import annotations

import json
from collections import Counter
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from conftest import Backend
from fake_loom import FakeLoom
from loom_chat_app import inventory, metrics
from loom_chat_app.adapters.base import PlatformError
from loom_chat_app.adapters.testing import MemoryPlatform
from loom_chat_app.lifecycle import Runner
from loom_chat_app.store.base import Store

from core.turns import QUESTION, TTL, both_passes, put, turn

pytestmark = pytest.mark.parametrize("backend", ["embedded"], indirect=True)

ROWS: list[dict[str, Any]] = json.loads(
    (Path(__file__).parents[1] / "fixtures" / "outcomes.json").read_text(encoding="utf-8")
)
# The answers the app acts on itself: the two to a turn key another request holds, no
# room for the answer or an audience not every Loom replica reads yet, and a person
# Loom refuses to act for.
OWN = {
    ("ANSWER_ALREADY_STARTED", "running"),
    ("ANSWER_ALREADY_STARTED", "completed"),
    ("OVERLOADED", ""),
    ("OVERLOADED", "answer_slots"),
    ("OVERLOADED", "rollout_incomplete"),
    ("AUTH_INSUFFICIENT", "subject_refused"),
}
PROBES = (
    "Traceback (most recent call last)",
    "/etc/loom/secret.pem",
    "sk-live-0000",
    "provider said: overloaded",
)
HELP = "#help"
HELPED = {"refused", "disabled", "misconfigured"}


def _id(row: dict[str, Any]) -> str:
    return f"{row['code']}-{row['reason'] or 'none'}"


@pytest.fixture
def misconfigured(monkeypatch: pytest.MonkeyPatch) -> Counter[str]:
    """`loom.chat_app.misconfigured_turns` by reason, counted during the test."""
    seen: Counter[str] = Counter()

    class Recorder:
        def add(self, amount: int, attributes: dict[str, str]) -> None:
            seen[attributes["reason"]] += amount

    monkeypatch.setattr(metrics, "MISCONFIGURED_TURNS", Recorder())
    return seen


def detail(row: dict[str, Any]) -> dict[str, Any]:
    """The error as the server sends it, with probes where the app must read nothing."""
    sent: dict[str, Any] = {
        "code": row["code"],
        "message": " ".join(PROBES),
        "next_step": row["next_step"],
        "outcome": row["outcome"],
        "trace": PROBES[0],
        "provider_error": PROBES[3],
        "key_file": PROBES[1],
    }
    if row["reason"]:
        sent["reason"] = row["reason"]
    if row["retry_after_s"] is not None:
        sent["retry_after_s"] = row["retry_after_s"]
    return sent


@pytest.mark.parametrize("row", [r for r in ROWS if (r["code"], r["reason"]) not in OWN], ids=_id)
async def test_an_error_posts_loom_s_next_step_and_nothing_else_of_it(
    store: Store,
    platform: MemoryPlatform,
    fake_loom: FakeLoom,
    make_runner: Callable[..., Runner],
    misconfigured: Counter[str],
    capsys: pytest.CaptureFixture[str],
    row: dict[str, Any],
) -> None:
    if row["in_stream"]:
        fake_loom.stream_errors[QUESTION] = {**detail(row), "status": row["status"]}
    else:
        fake_loom.errors[QUESTION] = (row["status"], detail(row))
    tid = await put(store, platform)
    await both_passes(store, make_runner(ui={"help_pointer": HELP}))
    failed = await turn(store, tid)
    assert (failed.state, failed.outcome) == ("failed", row["outcome"])
    assert failed.reason == (row["reason"] or row["code"].lower())
    [note] = platform.posts
    vars = {
        "next_step": row["next_step"],
        "help": inventory.help_text(HELP) if row["outcome"] in HELPED else "",
        "request_id": failed.request_id,
    }
    assert note.payload == inventory.render(platform, "loom_failure", vars)
    written = json.dumps([p.payload.body for p in platform.posts]) + capsys.readouterr().err
    for probe in PROBES:
        assert probe not in written
    want = {failed.reason: 1} if row["outcome"] == "misconfigured" else {}
    assert misconfigured == want


@pytest.mark.parametrize(
    ("reason", "kept"),
    [
        ("answer_slots", "answer_slots"),
        ("rollout_incomplete", "rollout_incomplete"),
        ("", "overloaded"),
    ],
)
async def test_no_room_in_loom_waits_again_uncounted_with_only_its_progress_post(
    store: Store,
    backend: Backend,
    platform: MemoryPlatform,
    fake_loom: FakeLoom,
    make_runner: Callable[..., Runner],
    reason: str,
    kept: str,
) -> None:
    row = next(r for r in ROWS if r["code"] == "OVERLOADED" and r["reason"] == reason)
    fake_loom.errors[QUESTION] = (row["status"], detail(row))
    runner = make_runner()
    tid = await put(store, platform)
    await both_passes(store, runner)
    waiting = await turn(store, tid)
    assert (waiting.state, waiting.reason, waiting.attempts) == ("admitted", kept, 0)
    assert [p.payload.entry for p in platform.posts] == ["progress"]  # it waits with the turn
    # Loom named a wait: the turn is not due before it.
    assert await store.pick(runner.holder, TTL) is None
    del fake_loom.errors[QUESTION]
    await backend.make_due()
    answering = await store.pick(runner.holder, TTL)
    assert answering is not None
    await runner.run_turn(answering)
    assert (await turn(store, tid)).state == "posted"


async def test_no_room_past_the_turn_s_wait_tells_the_asker_the_app_is_busy(
    store: Store, platform: MemoryPlatform, fake_loom: FakeLoom, make_runner: Callable[..., Runner]
) -> None:
    row = next(r for r in ROWS if r["code"] == "OVERLOADED" and r["reason"])
    fake_loom.errors[QUESTION] = (row["status"], detail(row))  # wait 7 s
    tid = await put(store, platform)
    await both_passes(store, make_runner(limits={"queue_wait_s": 5}))
    busy = await turn(store, tid)
    assert (busy.state, busy.outcome, busy.reason) == ("failed", "rate_limited", "queue_wait")
    [note] = platform.posts
    assert note.text == "I'm busy right now; try again in a minute."
    assert len(fake_loom.requests) == 1


async def test_a_person_loom_refuses_to_act_for_is_told_in_the_app_s_words(
    store: Store, platform: MemoryPlatform, fake_loom: FakeLoom, make_runner: Callable[..., Runner]
) -> None:
    row = next(r for r in ROWS if r["reason"] == "subject_refused")
    fake_loom.errors[QUESTION] = (row["status"], detail(row))
    tid = await put(store, platform)
    await both_passes(store, make_runner(ui={"help_pointer": HELP}))
    refused = await turn(store, tid)
    assert (refused.state, refused.outcome, refused.reason) == (
        "failed",
        "refused",
        "subject_refused",
    )
    [note] = platform.posts
    assert note.payload.entry == "revoked"
    assert note.text == "Your account can't use this app. For help: #help."


async def test_a_misconfigured_turn_counts_once_however_many_attempts_its_note_takes(
    store: Store,
    backend: Backend,
    platform: MemoryPlatform,
    fake_loom: FakeLoom,
    make_runner: Callable[..., Runner],
    misconfigured: Counter[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    row = next(r for r in ROWS if r["outcome"] == "misconfigured" and not r["in_stream"])
    fake_loom.errors[QUESTION] = (row["status"], detail(row))
    post = platform.post
    failures = [PlatformError("internal_error", retryable=True)]

    async def flaky(*args: Any, **kwargs: Any) -> Any:
        if failures and kwargs["metadata"]["part"] != "progress":
            raise failures.pop()
        return await post(*args, **kwargs)

    monkeypatch.setattr(platform, "post", flaky)
    runner = make_runner()
    tid = await put(store, platform)
    await both_passes(store, runner)
    assert (await turn(store, tid)).state == "stored" and misconfigured == {}
    await backend.make_due()
    await both_passes(store, runner)
    failed = await turn(store, tid)
    assert (failed.state, failed.outcome) == ("failed", "misconfigured")
    assert len(platform.posts) == 1 and misconfigured == {failed.reason: 1}


async def test_a_completed_turn_key_with_no_answer_post_says_the_answer_was_lost(
    store: Store, platform: MemoryPlatform, fake_loom: FakeLoom, make_runner: Callable[..., Runner]
) -> None:
    tid = await put(store, platform)
    fake_loom.complete(tid, "run-7")
    await both_passes(store, make_runner())
    done = await turn(store, tid)
    assert (done.state, done.outcome, done.reason, done.run_id) == (
        "failed",
        "duplicate",
        "completed",
        "run-7",
    )
    [note] = platform.posts
    assert note.payload == inventory.render(
        platform, "lost_answer", {"request_id": done.request_id}
    )


async def test_a_running_turn_key_is_asked_again_with_only_its_progress_post(
    store: Store, platform: MemoryPlatform, fake_loom: FakeLoom, make_runner: Callable[..., Runner]
) -> None:
    tid = await put(store, platform)
    fake_loom.errors[QUESTION] = (
        409,
        {"code": "ANSWER_ALREADY_STARTED", "reason": "running", "run_id": "run-9"},
    )
    await both_passes(store, make_runner())
    waiting = await turn(store, tid)
    assert (waiting.state, waiting.reason) == ("stored", "running")
    assert [p.payload.entry for p in platform.posts] == ["progress"]  # it waits with the turn


async def test_a_cut_stream_is_asked_again_until_the_turn_is_dead(
    store: Store,
    backend: Backend,
    platform: MemoryPlatform,
    fake_loom: FakeLoom,
    make_runner: Callable[..., Runner],
) -> None:
    # The stream stops after its text, with no citations, completion or end.
    fake_loom.events = fake_loom.events[:8]
    runner = make_runner(max_attempts=2)
    tid = await put(store, platform)
    await both_passes(store, runner)
    assert (await turn(store, tid)).state == "stored"
    await backend.make_due()
    await both_passes(store, runner)
    dead = await turn(store, tid)
    assert (dead.state, dead.reason) == ("dead", "max_attempts")
    assert len(fake_loom.requests) == 2 and platform.posts == []


# The fixture's one citation, which a case may leave unverified.
MARKER = "[doc:handbook/deploys.md § Deploys > Freeze]"


@pytest.mark.parametrize(
    ("text", "verified"),
    [
        (" ", True),
        # A link reference definition alone shows nothing.
        ("[freeze]: https://wiki.example.com/handbook/deploys", True),
        # So does a marker Loom could not verify, which is removed.
        (MARKER, False),
    ],
    ids=["blank", "link_definition", "unverified_marker"],
)
async def test_an_answer_with_nothing_to_show_posts_the_fixed_sentence(
    store: Store,
    platform: MemoryPlatform,
    fake_loom: FakeLoom,
    make_runner: Callable[..., Runner],
    text: str,
    verified: bool,
) -> None:
    fake_loom.answers[QUESTION] = text
    for event in fake_loom.events:
        if isinstance(event, dict) and event.get("object") == "loom.citations":
            event["citations"] = [{**c, "verified": verified} for c in event["citations"]]
    tid = await put(store, platform)
    await both_passes(store, make_runner())
    failed = await turn(store, tid)
    assert (failed.state, failed.outcome, failed.reason) == ("failed", "error", "empty_answer")
    [note] = platform.posts
    assert note.payload == inventory.render(
        platform, "empty_answer", {"request_id": failed.request_id}
    )
    assert note.text == (
        f"The assistant returned no answer; try again in a minute. Request {failed.request_id}."
    )


async def test_a_failed_person_lookup_is_asked_again_with_no_post(
    store: Store, platform: MemoryPlatform, fake_loom: FakeLoom, make_runner: Callable[..., Runner]
) -> None:
    platform.person_error = PlatformError("internal_error", retryable=True)
    tid = await put(store, platform)
    await both_passes(store, make_runner())
    retried = await turn(store, tid)
    assert (retried.state, retried.reason, retried.attempts) == ("stored", "internal_error", 1)
    assert fake_loom.requests == [] and platform.posts == []

"""An answer's thumbs: each click records the voter's label in Loom acting for them, a
thumbs-down opens a dialog for a closer label and a note, and a Loom that predates labels
gets a local row instead. No log line, metric or store row holds the voter or a note."""

from __future__ import annotations

import asyncio
import dataclasses
import json
from collections import Counter
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any

import pytest
from conftest import Backend, eventually
from core.turns import both_passes, put
from fake_loom import ABSENT, FakeLoom
from loom_chat_app import feedback, intake, inventory, metrics
from loom_chat_app.adapters.base import PlatformError, PlatformEvent, Target
from loom_chat_app.adapters.slack import blocks
from loom_chat_app.adapters.testing import MemoryPlatform, MemoryPost, member
from loom_chat_app.feedback import Feedback
from loom_chat_app.lifecycle import Runner
from loom_chat_app.loom_client import LoomFailure
from loom_chat_app.renderer import ir
from loom_chat_app.store.base import Store

TAKES_LABELS = {"feedback_recorded": True, "feedback_note_chars": 500}
VOTER = "member-2"
NOTE = "It should have named the Friday freeze window"


@pytest.fixture
def counted(monkeypatch: pytest.MonkeyPatch) -> Counter[str]:
    """`loom.chat_app.answer_feedback` by value, counted during the test."""
    seen: Counter[str] = Counter()

    class Recorder:
        def add(self, amount: int, attributes: dict[str, str]) -> None:
            seen[attributes["value"]] += amount

    monkeypatch.setattr(metrics, "ANSWER_FEEDBACK", Recorder())
    return seen


async def answered(
    store: Store,
    platform: MemoryPlatform,
    runner: Runner,
    fake_loom: FakeLoom,
    completion: dict[str, Any] | None = None,
    key: str = "m1",
) -> MemoryPost:
    """A question answered in the direct conversation, its completion's fields replaced by
    `completion`: the answer's post."""
    fake_loom.completion = TAKES_LABELS if completion is None else completion
    await put(store, platform, key)
    await both_passes(store, runner)
    [post] = [
        p for p in platform.posts if p.payload.entry == "answer" and p.target.thread_key == key
    ]
    return post


def buttons(post: MemoryPost) -> dict[str, str]:
    """The post's buttons: each action's value."""
    return {action: value for action, _, value in post.payload.body.get("buttons", [])}


def click(post: MemoryPost, action: str, by: str = VOTER) -> PlatformEvent:
    return PlatformEvent(
        "action",
        "testing",
        "workspace-1",
        post.posted.conversation,
        post.posted.key,
        post.target.thread_key,
        by,
        datetime.now(UTC),
        False,
        "",
        "tag-click",
        action=action,
        value=buttons(post)[action],
        trigger="trigger-1",
    )


def sent(platform: MemoryPlatform, values: dict[str, str], by: str = VOTER) -> PlatformEvent:
    """The dialog the last click opened, sent with `values`."""
    _, dialog = platform.dialogs[-1]
    return PlatformEvent(
        "dialog_submit",
        "testing",
        "workspace-1",
        "",
        "",
        "",
        by,
        datetime.now(UTC),
        False,
        "",
        "tag-dialog",
        action=dialog.entry,
        values=values,
        private=dialog.private,
    )


def private(platform: MemoryPlatform) -> list[tuple[str, str, str]]:
    """Each private post: its entry, text and who sees it."""
    return [(p.payload.entry, p.text, p.private_to) for p in platform.posts if p.private_to]


def labels(fake_loom: FakeLoom) -> list[tuple[str, str | None, str]]:
    """Each submit: its label, its note and the person it acted for."""
    return [
        (body["label"], body.get("note"), headers["X-Loom-On-Behalf-Of"])
        for body, headers in fake_loom.feedback_asked
    ]


def log_lines(err: str, event: str) -> list[dict[str, Any]]:
    lines = [json.loads(line) for line in err.splitlines() if line.startswith("{")]
    return [line for line in lines if line["event"] == event]


async def test_a_thumbs_up_records_correct_acting_for_the_voter_and_thanks_them_once(
    store: Store,
    platform: MemoryPlatform,
    fake_loom: FakeLoom,
    make_runner: Callable[..., Runner],
    counted: Counter[str],
    capsys: pytest.CaptureFixture[str],
) -> None:
    runner = make_runner()
    post = await answered(store, platform, runner, fake_loom)
    votes = Feedback(runner)
    await votes.handle(click(post, "fb_up"))
    assert labels(fake_loom) == [("correct", None, f"{VOTER}@example.com")]
    [(body, headers)] = fake_loom.feedback_asked
    assert body == {
        "org": "acme",
        "run_id": "run-1",
        "label": "correct",
        "consumer": "loom-chat-app",
    }
    thanks = ("feedback_thanks", "Thanks; your feedback was recorded.", VOTER)
    assert private(platform) == [thanks]
    assert counted == {"correct": 1}
    [line] = log_lines(capsys.readouterr().err, "feedback")
    assert line == {
        "level": "info",
        "event": "feedback",
        "value": "correct",
        "run_id": "run-1",
        "request_id": headers["X-Request-Id"],
        "conversation_type": "im",
        "result": "recorded",
    }
    # A second vote on the run is recorded and thanked no more.
    await votes.handle(click(post, "fb_up"))
    assert len(fake_loom.feedback_asked) == 2 and private(platform) == [thanks]


async def test_a_thumbs_down_opens_the_dialog_then_records_unsure(
    store: Store,
    platform: MemoryPlatform,
    fake_loom: FakeLoom,
    make_runner: Callable[..., Runner],
    counted: Counter[str],
) -> None:
    runner = make_runner()
    post = await answered(store, platform, runner, fake_loom)
    votes = Feedback(runner)
    await votes.handle(click(post, "fb_up"))
    await votes.handle(click(post, "fb_down"))
    assert fake_loom.labels == {("run-1", f"{VOTER}@example.com"): "unsure"}
    [(trigger, dialog)] = platform.dialogs
    assert (trigger, dialog.entry, dialog.title, dialog.note_chars) == (
        "trigger-1",
        "feedback_dialog",
        "Feedback",
        500,
    )
    assert dialog.choices == (("wrong", "Wrong"), ("partly_correct", "Partly correct"))
    held = json.loads(dialog.private)
    assert held == {"t": post.metadata["turn_id"], "r": "run-1", "c": "dm-1", "h": "m1"}
    # The click is not thanked: its dialog is.
    assert [e for e, _, _ in private(platform)] == ["feedback_thanks"]
    assert counted == {"correct": 1, "unsure": 1}


@pytest.mark.parametrize(
    ("first", "then", "kept"),
    [
        ("fb_down", {"choice": "wrong", "note": NOTE}, "wrong"),
        ("fb_up", "fb_down", "unsure"),
    ],
)
async def test_a_label_given_while_the_last_is_slow_to_land_is_the_one_kept(
    store: Store,
    platform: MemoryPlatform,
    fake_loom: FakeLoom,
    make_runner: Callable[..., Runner],
    first: str,
    then: str | dict[str, str],
    kept: str,
) -> None:
    runner = make_runner()
    post = await answered(store, platform, runner, fake_loom)
    # The first label takes a while to land, as a submit that waits out a rate limit.
    fake_loom.feedback_delays_s = [0.5]
    votes = Feedback(runner)
    clicked = asyncio.create_task(votes.handle(click(post, first)))
    await eventually(lambda: bool(fake_loom.feedback_asked))
    second = sent(platform, then) if isinstance(then, dict) else click(post, then)
    await asyncio.gather(clicked, votes.handle(second))
    # The second waited for the first to land, so Loom keeps the second.
    assert len(fake_loom.feedback_asked) == 2
    assert fake_loom.labels == {("run-1", f"{VOTER}@example.com"): kept}


async def test_a_click_that_leaves_with_no_label_keeps_the_line(
    store: Store,
    platform: MemoryPlatform,
    fake_loom: FakeLoom,
    make_runner: Callable[..., Runner],
) -> None:
    runner = make_runner()
    post = await answered(store, platform, runner, fake_loom)
    # The thumbs-up is slow to land, and the thumbs-down after it leaves with no label,
    # its voter unread.
    fake_loom.feedback_delays_s = [0.5]
    votes = Feedback(runner)
    up = asyncio.create_task(votes.handle(click(post, "fb_up")))
    await eventually(lambda: bool(fake_loom.feedback_asked))
    platform.person_error = PlatformError("ratelimited", retryable=True)
    left = asyncio.create_task(votes.handle(click(post, "fb_down")))
    await eventually(
        lambda: ("feedback_failed", VOTER) in [(e, to) for e, _, to in private(platform)]
    )
    platform.person_error = None
    await asyncio.gather(up, left, votes.handle(click(post, "fb_down")))
    # The third click still waited for the first to land, so Loom keeps the third.
    assert [body["label"] for body, _ in fake_loom.feedback_asked] == ["correct", "unsure"]
    assert fake_loom.labels == {("run-1", f"{VOTER}@example.com"): "unsure"}


async def test_the_dialog_opens_within_the_trigger_window_while_the_owner_read_is_slow(
    store: Store, platform: MemoryPlatform, fake_loom: FakeLoom, make_runner: Callable[..., Runner]
) -> None:
    runner = make_runner(ui={"help_pointer": "#help"})
    post = await answered(store, platform, runner, fake_loom)
    fake_loom.stewards["namespace"] = {"found": True, "item": {"steward": "ada@example.com"}}
    fake_loom.stewardship_delay_s = 3.0
    started = asyncio.get_running_loop().time()
    voting = asyncio.create_task(Feedback(runner).handle(click(post, "fb_down")))
    await eventually(lambda: bool(platform.dialogs), 2.5)
    assert asyncio.get_running_loop().time() - started < 2.0
    [(_, dialog)] = platform.dialogs
    # The owner read did not answer in time; the help pointer shows.
    assert [ir.plain_blocks((b,)) for b in dialog.blocks] == ["For help: #help."]
    await voting
    assert labels(fake_loom)[-1][0] == "unsure"


async def test_the_dialog_names_the_owner_when_loom_says_in_time(
    store: Store, platform: MemoryPlatform, fake_loom: FakeLoom, make_runner: Callable[..., Runner]
) -> None:
    runner = make_runner()
    post = await answered(store, platform, runner, fake_loom)
    fake_loom.stewards["namespace"] = {"found": True, "item": {"steward": "ada@example.com"}}
    await Feedback(runner).handle(click(post, "fb_down"))
    [(_, dialog)] = platform.dialogs
    assert [ir.plain_blocks((b,)) for b in dialog.blocks] == ["Maintained by ada@example.com."]
    [(body, headers)] = fake_loom.stewardship_asked
    assert (body["namespace"], body["target_kind"]) == ("handbook", "namespace")
    assert headers["X-Loom-On-Behalf-Of"] == f"{VOTER}@example.com"


@pytest.mark.parametrize(
    ("values", "want"),
    [
        ({"choice": "wrong"}, [("wrong", None)]),
        ({"choice": "partly_correct", "note": f"  {NOTE} "}, [("partly_correct", NOTE)]),
        ({"note": NOTE}, [("unsure", NOTE)]),
        ({}, []),
        ({"choice": "retracted"}, []),
    ],
)
async def test_the_dialog_sends_its_choice_or_a_note_alone_as_unsure(
    store: Store,
    platform: MemoryPlatform,
    fake_loom: FakeLoom,
    make_runner: Callable[..., Runner],
    values: dict[str, str],
    want: list[tuple[str, str | None]],
) -> None:
    runner = make_runner()
    post = await answered(store, platform, runner, fake_loom)
    votes = Feedback(runner)
    await votes.handle(click(post, "fb_down"))
    await votes.handle(sent(platform, values))
    voter = f"{VOTER}@example.com"
    assert labels(fake_loom) == [("unsure", None, voter)] + [(v, n, voter) for v, n in want]
    thanked = [e for e, _, _ in private(platform)]
    assert thanked == (["feedback_thanks"] if want else [])
    # The dialog's thanks goes where the click was.
    if want:
        [note] = [p for p in platform.posts if p.private_to]
        assert note.target == Target("dm-1", "m1")


async def test_buttons_follow_whether_the_answer_takes_a_label(
    store: Store, platform: MemoryPlatform, fake_loom: FakeLoom, make_runner: Callable[..., Runner]
) -> None:
    runner = make_runner()
    taking = await answered(store, platform, runner, fake_loom, key="m1")
    assert list(buttons(taking)) == ["fb_up", "fb_down", "delete"]
    assert taking.payload.body["labels"] == {"fb_up": "Helpful", "fb_down": "Not helpful"}
    turn_id = taking.metadata["turn_id"]
    assert json.loads(buttons(taking)["fb_down"]) == {"t": turn_id, "r": "run-1", "n": 500}
    assert json.loads(buttons(taking)["delete"]) == {"t": turn_id, "r": "run-1"}
    refusing = {"feedback_recorded": False, "feedback_note_chars": 500}
    stored_none = await answered(store, platform, runner, fake_loom, refusing, key="m2")
    assert list(buttons(stored_none)) == ["delete"]
    # A Loom that predates labels does not say: the thumbs show, with no note.
    older = {"feedback_recorded": ABSENT, "feedback_note_chars": ABSENT}
    predating = await answered(store, platform, runner, fake_loom, older, key="m3")
    assert list(buttons(predating)) == ["fb_up", "fb_down", "delete"]
    assert json.loads(buttons(predating)["fb_down"])["n"] == 0
    off = make_runner(feedback={"enabled": False})
    switched_off = await answered(store, platform, off, fake_loom, key="m4")
    assert list(buttons(switched_off)) == ["delete"]


def test_the_slack_thumbs_carry_their_names_in_words() -> None:
    ref = '{"t":"t1","r":"run-1"}'
    doc = inventory.document("answer_actions", {"up": ref, "down": ref, "delete": ref})
    up, down, delete = blocks.render(doc).body["blocks"][0]["elements"]
    named = [(b["text"]["text"], b.get("accessibility_label")) for b in (up, down, delete)]
    assert named == [("👍", "Helpful"), ("👎", "Not helpful"), ("Delete", None)]


async def test_a_note_bound_of_zero_opens_a_dialog_with_no_note(
    store: Store, platform: MemoryPlatform, fake_loom: FakeLoom, make_runner: Callable[..., Runner]
) -> None:
    runner = make_runner()
    no_note = {"feedback_recorded": True, "feedback_note_chars": 0}
    post = await answered(store, platform, runner, fake_loom, no_note)
    await Feedback(runner).handle(click(post, "fb_down"))
    [(_, dialog)] = platform.dialogs
    assert dialog.note_chars == 0


async def test_a_note_over_a_lowered_bound_is_refused_once_and_never_cut(
    store: Store, platform: MemoryPlatform, fake_loom: FakeLoom, make_runner: Callable[..., Runner]
) -> None:
    runner = make_runner()
    post = await answered(store, platform, runner, fake_loom)
    votes = Feedback(runner)
    await votes.handle(click(post, "fb_down"))
    refused = {
        "code": "VALIDATION_FAILED",
        "message": "the note is too long",
        "reason": "note_too_long",
        "limit": 200,
    }
    fake_loom.feedback_errors = [(422, refused)]
    await votes.handle(sent(platform, {"choice": "wrong", "note": NOTE * 10}))
    assert [label for label, _, _ in labels(fake_loom)] == ["unsure", "wrong"]
    said = (
        "I couldn't record your feedback: the note is longer than the 200 characters allowed "
        "now. Shorten it and choose 👎 again."
    )
    assert private(platform) == [("feedback_note_too_long", said, VOTER)]
    assert fake_loom.labels == {("run-1", f"{VOTER}@example.com"): "unsure"}


@pytest.mark.parametrize("backend", ["embedded"], indirect=True)
async def test_a_loom_without_labels_keeps_the_vote_locally_and_still_counts_it(
    backend: Backend,
    platform: MemoryPlatform,
    fake_loom: FakeLoom,
    make_runner: Callable[..., Runner],
    counted: Counter[str],
) -> None:
    runner = make_runner()
    older = {"feedback_recorded": ABSENT, "feedback_note_chars": ABSENT}
    post = await answered(backend.store, platform, runner, fake_loom, older)
    fake_loom.feedback_served = False
    votes = Feedback(runner)
    await votes.handle(click(post, "fb_up"))
    rows = backend.lite(
        "SELECT run_id, voter, platform, workspace, value FROM chat_feedback_fallback"
    )
    assert [tuple(r) for r in rows] == [("run-1", VOTER, "testing", "workspace-1", "correct")]
    # A second click replaces the value, and the thumbs-down is thanked by its dialog.
    await votes.handle(click(post, "fb_down"))
    await votes.handle(sent(platform, {"choice": "wrong", "note": NOTE}))
    rows = backend.lite("SELECT run_id, voter, value FROM chat_feedback_fallback")
    assert [tuple(r) for r in rows] == [("run-1", VOTER, "wrong")]
    assert counted == {"correct": 1, "unsure": 1, "wrong": 1}
    assert [e for e, _, _ in private(platform)] == ["feedback_thanks"]
    # The note was sent to Loom, which refused the op, and is kept nowhere.
    assert NOTE not in await backend.dump()


async def test_the_fallback_rows_are_forgotten_with_the_voter(
    backend: Backend,
    platform: MemoryPlatform,
    fake_loom: FakeLoom,
    make_runner: Callable[..., Runner],
) -> None:
    runner = make_runner()
    older = {"feedback_recorded": ABSENT, "feedback_note_chars": ABSENT}
    post = await answered(backend.store, platform, runner, fake_loom, older)
    fake_loom.feedback_served = False
    await Feedback(runner).handle(click(post, "fb_up"))
    assert VOTER in await backend.dump()
    _, feedback_rows, _, _ = await backend.store.forget("testing", VOTER, None)
    assert feedback_rows == 1
    assert VOTER not in await backend.dump()


async def test_a_coded_not_found_is_a_refusal_kept_nowhere(
    backend: Backend,
    platform: MemoryPlatform,
    fake_loom: FakeLoom,
    make_runner: Callable[..., Runner],
    counted: Counter[str],
    capsys: pytest.CaptureFixture[str],
) -> None:
    runner = make_runner()
    post = await answered(backend.store, platform, runner, fake_loom)
    missing = {"code": "RESOURCE_NOT_FOUND", "message": "answer run 'run-1' was not found"}
    fake_loom.feedback_errors = [(404, missing)]
    await Feedback(runner).handle(click(post, "fb_up"))
    said = "I couldn't record your feedback; try again in a minute."
    assert private(platform) == [("feedback_failed", said, VOTER)]
    assert counted == {} and VOTER not in await backend.dump()
    [line] = log_lines(capsys.readouterr().err, "feedback")
    assert (line["result"], line["error"]) == ("failed", "RESOURCE_NOT_FOUND")


def test_only_an_unserved_op_falls_back() -> None:
    def failure(code: str, status: int, detail: dict[str, Any]) -> LoomFailure:
        return LoomFailure(code, status=status, detail=detail)

    assert feedback.op_not_served(failure("RESOURCE_NOT_FOUND", 404, {"message": "Not Found"}))
    assert feedback.op_not_served(failure("UNKNOWN_OP", 404, {"code": "UNKNOWN_OP"}))
    coded = {"code": "RESOURCE_NOT_FOUND", "message": "no run"}
    assert not feedback.op_not_served(failure("RESOURCE_NOT_FOUND", 404, coded))
    assert not feedback.op_not_served(failure("BACKEND_UNAVAILABLE", 503, {}))


@pytest.mark.parametrize(
    ("pointer", "said"),
    [
        ("#help", "I can't record feedback from your account. For help: #help."),
        ("", "I can't record feedback from your account."),
    ],
)
async def test_a_vote_from_a_person_the_app_cannot_map_is_refused(
    store: Store,
    platform: MemoryPlatform,
    fake_loom: FakeLoom,
    make_runner: Callable[..., Runner],
    counted: Counter[str],
    pointer: str,
    said: str,
) -> None:
    runner = make_runner(ui={"help_pointer": pointer})
    post = await answered(store, platform, runner, fake_loom)
    platform.people[VOTER] = member(VOTER, email="someone@elsewhere.example.org")
    await Feedback(runner).handle(click(post, "fb_down"))
    assert private(platform) == [("feedback_refused", said, VOTER)]
    assert fake_loom.feedback_asked == [] and platform.dialogs == [] and counted == {}


async def test_no_log_line_or_row_holds_the_voter_or_the_note(
    backend: Backend,
    platform: MemoryPlatform,
    fake_loom: FakeLoom,
    make_runner: Callable[..., Runner],
    capsys: pytest.CaptureFixture[str],
) -> None:
    runner = make_runner()
    post = await answered(backend.store, platform, runner, fake_loom)
    votes = Feedback(runner)
    await votes.handle(click(post, "fb_down"))
    await votes.handle(sent(platform, {"choice": "wrong", "note": NOTE}))
    assert labels(fake_loom)[-1] == ("wrong", NOTE, f"{VOTER}@example.com")
    err = capsys.readouterr().err
    assert VOTER not in err and NOTE not in err
    assert NOTE not in await backend.dump()
    _, dialog = platform.dialogs[-1]
    assert NOTE not in dialog.private and VOTER not in dialog.private


async def test_intake_acks_each_click_and_dialog_then_hands_it_over(
    store: Store, platform: MemoryPlatform, fake_loom: FakeLoom, make_runner: Callable[..., Runner]
) -> None:
    runner = make_runner()
    post = await answered(store, platform, runner, fake_loom)
    handed: list[PlatformEvent] = []
    stopped: list[PlatformEvent] = []
    stop = dataclasses.replace(click(post, "delete"), action="stop", value="turn-1")
    vote, dialog = click(post, "fb_up"), sent_dialog(post)
    for e in (vote, dialog, stop):
        await intake.take(
            e, store, platform, lambda: None, on_stop=stopped.append, on_action=handed.append
        )
    assert (handed, stopped, platform.acks[-3:]) == ([vote, dialog], [stop], [vote, dialog, stop])
    # The handler runs each in a task of its own.
    Feedback(runner).on_event(vote)
    await eventually(lambda: bool(fake_loom.feedback_asked))
    assert labels(fake_loom) == [("correct", None, f"{VOTER}@example.com")]


def sent_dialog(post: MemoryPost) -> PlatformEvent:
    private = json.dumps({"t": post.metadata["turn_id"], "r": "run-1", "c": "dm-1", "h": "m1"})
    return PlatformEvent(
        "dialog_submit",
        "testing",
        "workspace-1",
        "",
        "",
        "",
        VOTER,
        datetime.now(UTC),
        False,
        "",
        "tag-dialog",
        action="feedback_dialog",
        values={"choice": "wrong"},
        private=private,
    )

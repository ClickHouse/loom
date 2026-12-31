"""A question and its thread: the history a follow-up sends, the cap on a long direct
conversation, the session title, the late-reply line, the queued note, an edit that adds
the app's mention, and an answer delivered to the asker with the question it answers and
the follow-ups under it. Each case runs on both in-memory platforms."""

from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from conftest import T0, ask
from fake_loom import FakeLoom
from loom_chat_app import intake, threads
from loom_chat_app.adapters.base import (
    THREAD_MAX,
    ConversationInfo,
    MessageRef,
    PlatformError,
    Target,
)
from loom_chat_app.adapters.testing import MemoryPlatform, dm_conversation, message
from loom_chat_app.lifecycle import Runner
from loom_chat_app.renderer import ir
from loom_chat_app.store.base import Store, turn_id

from core.turns import QUESTION, TTL, both_passes, put, turn

ROOT = "t0"  # the key of the thread's first message, which the replies are under
QUEUED = "I'll answer this after the current question."


def at(seconds: float) -> datetime:
    return T0 + timedelta(seconds=seconds)


def said(
    platform: MemoryPlatform,
    key: str,
    author: str,
    text: str,
    seconds: float,
    *,
    conversation: str = "channel-1",
    thread: str = ROOT,
    **kind: Any,
) -> None:
    """A message posted `seconds` after T0, a reply under `thread` unless it is its root
    or `thread` is empty."""
    ref = MessageRef(conversation, key)
    platform.messages[ref] = message(ref, author, text, at(seconds), **kind)
    if thread and thread != key:
        platform.thread_of[ref] = thread


def public(platform: MemoryPlatform) -> None:
    platform.conversations["channel-1"] = ConversationInfo("public", external=False)
    platform.members_of["channel-1"] = ["member-1", "member-2"]


def private(platform: MemoryPlatform) -> None:
    platform.conversations["channel-1"] = ConversationInfo("private", external=False)
    platform.members_of["channel-1"] = ["member-1", "member-2"]


async def follow_up(store: Store, platform: MemoryPlatform, runner: Runner, **event: Any) -> str:
    event = {"conversation": "channel-1", "thread_key": ROOT, "kind": "follow_up"} | event
    tid = await put(store, platform, "q1", **event)
    await both_passes(store, runner)
    return tid


def logged(capsys: pytest.CaptureFixture[str], event: str) -> list[dict[str, Any]]:
    lines = [json.loads(line) for line in capsys.readouterr().err.splitlines()]
    return [line for line in lines if line["event"] == event]


def answer_post(platform: MemoryPlatform) -> Any:
    [answer] = [p for p in platform.posts if p.metadata.get("part") == "answer"]
    return answer


ANSWERED = "Deploys freeze from Friday noon [1]."


def header_lines(post: Any) -> list[str]:
    """The lines an answer post shows before the answer's own text."""
    lines = [line for line in post.text.split("\n") if line]
    return lines[: lines.index(ANSWERED)]


def test_the_rendering_helpers_write_one_plain_form() -> None:
    assert threads.ref_text("general", "C1") == "#general (id C1)"
    assert threads.ref_text("", "C1") == "#(id C1)"
    assert ir.link_text("the guide", "https://example.com/g") == (
        "the guide (https://example.com/g)"
    )
    assert ir.link_text("", "https://example.com/g") == "https://example.com/g"
    assert ir.link_text("https://example.com/g", "https://example.com/g") == (
        "https://example.com/g"
    )
    assert threads.attachment_text("n" * 200) == f"[attachment: {'n' * 120}]"
    assert threads.cut("short") == "short"
    assert threads.cut("x" * 30, 20) == "x" * 14 + " [cut]"


def test_a_session_title_is_the_question_s_first_characters_on_one_line() -> None:
    assert threads.session_title("When are\n  deploys   frozen?") == "When are deploys frozen?"
    assert threads.session_title("q" * 100) == "q" * 60


def test_the_delivery_header_quotes_the_question_on_one_line_and_links_to_it() -> None:
    link = "https://chat.example.com/channel-1/m1"
    short = threads.delivery_header("When are\ndeploys frozen?", link)
    assert short == (
        ir.Quote((ir.Paragraph((ir.Text("When are deploys frozen?"),)),)),
        ir.Paragraph((ir.Link("Original message", link),)),
    )
    quoted, _ = threads.delivery_header("w" * 400, link)
    assert quoted == ir.Quote((ir.Paragraph((ir.Text("w" * 300 + "…"),)),))


async def test_a_follow_up_sends_the_newest_messages_of_its_thread_each_cut_and_labelled(
    store: Store,
    platform: MemoryPlatform,
    fake_loom: FakeLoom,
    make_runner: Callable[..., Runner],
    capsys: pytest.CaptureFixture[str],
) -> None:
    public(platform)
    names = {"member-1": "Ada", "member-2": "G" * 80}
    for i in range(60):
        author = "member-1" if i % 2 else "member-2"
        text = "p" * 40_000 if i == 59 else f"reply {i}"
        said(platform, ROOT if i == 0 else f"r{i}", author, text, i, author_name=names[author])
    await follow_up(store, platform, make_runner(), posted_at=at(120))
    *history, question = fake_loom.messages[-1]
    assert question == {"role": "user", "content": QUESTION}
    assert len(history) == 50
    assert history[0] == {
        "role": "user",
        "content": "reply 10",
        "speaker": "person",
        "name": "G" * 64,
    }
    assert history[1] == {"role": "user", "content": "reply 11", "speaker": "asker", "name": "Ada"}
    assert history[-1]["content"] == "p" * 19_994 + " [cut]"
    [line] = logged(capsys, "history")
    assert (line["items"], line["cut"]) == (50, 1)


async def test_a_follow_up_s_history_keeps_the_app_s_answers_and_leaves_its_other_posts_out(
    store: Store,
    platform: MemoryPlatform,
    fake_loom: FakeLoom,
    make_runner: Callable[..., Runner],
    capsys: pytest.CaptureFixture[str],
) -> None:
    public(platform)
    said(platform, ROOT, "member-1", "Who owns deploys?", 0, author_name="Ada")
    app = {"from_bot": True, "is_self": True}
    said(platform, "p1", "app", "Searching documents", 1, meta_part="progress", **app)
    said(platform, "a1", "app", "The platform team.", 2, meta_part="answer", **app)
    said(platform, "s1", "app", "Stopped.", 3, meta_part="stopped", **app)
    said(platform, "b1", "bot-1", "Build 12 passed.", 4, from_bot=True, author_name="Builds")
    said(platform, "e1", "member-2", "", 5, author_name="Grace")
    said(platform, "m2", "member-2", "Ask them in the channel.", 6, author_name="Grace")
    await follow_up(store, platform, make_runner(), posted_at=at(60))
    *history, _ = fake_loom.messages[-1]
    assert history == [
        {"role": "user", "content": "Who owns deploys?", "speaker": "asker", "name": "Ada"},
        {"role": "assistant", "content": "The platform team.", "speaker": "assistant"},
        {"role": "user", "content": "Build 12 passed.", "speaker": "bot", "name": "Builds"},
        {
            "role": "user",
            "content": "Ask them in the channel.",
            "speaker": "person",
            "name": "Grace",
        },
    ]
    # What Loom read of the history reaches the log as counts.
    [used] = logged(capsys, "history_used")
    assert (used["read"], used["left_out"], used["cut"]) == (4, 0, 0)


async def test_a_question_at_the_top_of_its_conversation_sends_no_history(
    store: Store, platform: MemoryPlatform, fake_loom: FakeLoom, make_runner: Callable[..., Runner]
) -> None:
    said(platform, "m0", "member-1", "An earlier question.", 0, conversation="dm-1", thread="")
    await put(store, platform, "m1", posted_at=at(60))
    await both_passes(store, make_runner())
    assert fake_loom.messages == [[{"role": "user", "content": QUESTION}]]


async def test_a_thread_read_that_stops_before_the_question_sends_none_of_it(
    store: Store,
    platform: MemoryPlatform,
    fake_loom: FakeLoom,
    make_runner: Callable[..., Runner],
    capsys: pytest.CaptureFixture[str],
) -> None:
    public(platform)
    for i in range(THREAD_MAX):
        said(platform, ROOT if i == 0 else f"r{i}", "member-2", f"reply {i}", i)
    await follow_up(store, platform, make_runner(), posted_at=at(THREAD_MAX))
    assert fake_loom.messages == [[{"role": "user", "content": QUESTION}]]
    [line] = logged(capsys, "history")
    assert (line["items"], line["truncated"]) == (0, True)


@pytest.mark.parametrize("in_thread", [False, True], ids=["top", "after_answer"])
async def test_a_question_that_is_only_the_app_s_mention_gets_a_note_and_loom_is_not_asked(
    store: Store,
    platform: MemoryPlatform,
    fake_loom: FakeLoom,
    make_runner: Callable[..., Runner],
    in_thread: bool,
) -> None:
    public(platform)
    if in_thread:
        said(platform, ROOT, "member-2", "Who owns deploys?", 0)
        app = {"from_bot": True, "is_self": True, "meta_part": "answer"}
        said(platform, "a1", "app", "The platform team.", 2, **app)
    # The platform's rendering removed the mention, which was all the message said.
    event = {"conversation": "channel-1", "kind": "mention", "text": "", "posted_at": at(60)}
    tid = await put(store, platform, "q1", thread_key=ROOT if in_thread else "q1", **event)
    await both_passes(store, make_runner())
    done = await turn(store, tid)
    assert (done.state, done.outcome, done.reason) == ("failed", "refused", "question_empty")
    notes = [(p.text, p.private_to) for p in platform.posts]
    assert notes == [("Write your question in the same message as the mention.", "member-1")]
    assert fake_loom.requests == []


@pytest.mark.parametrize(("before", "capped"), [(49, False), (50, True)])
async def test_past_the_cap_of_a_direct_conversation_the_cap_note_posts_and_loom_is_not_asked(
    store: Store,
    platform: MemoryPlatform,
    fake_loom: FakeLoom,
    make_runner: Callable[..., Runner],
    before: int,
    capped: bool,
) -> None:
    for i in range(before):
        said(
            platform,
            ROOT if i == 0 else f"r{i}",
            "member-1",
            f"question {i}",
            2 * i,
            conversation="dm-1",
        )
        # The app's answers are not counted.
        app = {"from_bot": True, "is_self": True, "meta_part": "answer"}
        said(platform, f"a{i}", "app", f"answer {i}", 2 * i + 1, conversation="dm-1", **app)
    tid = await follow_up(
        store, platform, make_runner(), conversation="dm-1", kind="direct", posted_at=at(500)
    )
    done = await turn(store, tid)
    notes = [p.text for p in platform.posts if p.metadata.get("part") == "note"]
    if capped:
        assert (done.state, done.outcome, done.reason) == ("posted", "dm_cap", "")
        assert notes == ["This chat is long; start a new chat to ask more."]
        assert fake_loom.requests == []
    else:
        assert (done.state, done.outcome) == ("posted", "ok")
        assert notes == []
        assert fake_loom.requests == [tid]


async def test_the_session_title_is_set_before_loom_is_asked(
    store: Store, platform: MemoryPlatform, fake_loom: FakeLoom, make_runner: Callable[..., Runner]
) -> None:
    text = "Which teams freeze deploys\nduring the holidays, and who approves an exception?"
    await put(store, platform, text=text)
    admitting = await store.pick_stored("replica-a", TTL)
    assert admitting is not None
    await make_runner().run_turn(admitting)
    assert fake_loom.requests == []
    # The second platform has no session status.
    titled = ["Which teams freeze deploys during the holidays, and who appr"]
    assert [title for _, _, title in platform.statuses] == (
        titled if platform.name == "testing" else []
    )


@pytest.mark.parametrize(
    ("late_s", "since", "line"),
    [
        (90, 3, "3 messages were posted since you asked."),
        (90, 1, "1 message was posted since you asked."),
        (90, 101, "More than 100 messages were posted since you asked."),
        (90, 0, ""),
        (30, 3, ""),
    ],
    ids=["late", "one", "many", "none_since", "on_time"],
)
async def test_a_late_answer_starts_with_how_many_messages_were_posted_since_its_question(
    store: Store,
    platform: MemoryPlatform,
    make_runner: Callable[..., Runner],
    late_s: int,
    since: int,
    line: str,
) -> None:
    for i in range(since):
        said(
            platform,
            f"n{i}",
            "member-1",
            f"later {i}",
            1 + i / 1000,
            conversation="dm-1",
            thread="",
        )
    await put(store, platform, "m1", posted_at=T0)
    await both_passes(store, make_runner(clock=lambda: at(late_s)))
    assert header_lines(answer_post(platform)) == ([line] if line else [])


async def test_a_question_behind_the_asker_s_open_one_in_its_thread_gets_the_queued_note(
    store: Store, platform: MemoryPlatform, make_runner: Callable[..., Runner]
) -> None:
    public(platform)
    said(platform, ROOT, "member-2", "Who owns deploys?", 0)
    runner = make_runner()
    event = {"conversation": "channel-1", "thread_key": ROOT, "kind": "follow_up"}
    await put(store, platform, "q1", posted_at=at(10), **event)
    await put(store, platform, "q2", posted_at=at(20), **event)
    await put(store, platform, "q3", posted_at=at(30), requester="member-2", **event)
    for _ in range(3):
        admitting = await store.pick_stored(runner.holder, TTL)
        assert admitting is not None
        await runner.run_turn(admitting)
    # Only the asker's second question waits on their first; another person's does not.
    queued = [p for p in platform.posts if p.text == QUEUED]
    assert [(p.target, p.private_to) for p in queued] == [(Target("channel-1", ROOT), "")]


async def test_under_delivery_to_the_asker_the_queued_note_is_for_the_asker_alone(
    store: Store, platform: MemoryPlatform, make_runner: Callable[..., Runner]
) -> None:
    private(platform)
    said(platform, ROOT, "member-2", "Who owns deploys?", 0)
    runner = make_runner()
    event = {"conversation": "channel-1", "thread_key": ROOT, "kind": "follow_up"}
    await put(store, platform, "q1", posted_at=at(10), **event)
    await put(store, platform, "q2", posted_at=at(20), **event)
    for _ in range(2):
        admitting = await store.pick_stored(runner.holder, TTL)
        assert admitting is not None
        await runner.run_turn(admitting)
    queued = [p for p in platform.posts if p.text == QUEUED]
    assert [(p.target, p.private_to) for p in queued] == [(Target("channel-1", ROOT), "member-1")]


async def test_an_edit_that_adds_the_app_s_mention_in_a_direct_conversation_is_answered(
    store: Store, platform: MemoryPlatform, fake_loom: FakeLoom, make_runner: Callable[..., Runner]
) -> None:
    sent = datetime.now(UTC) - timedelta(seconds=100)
    edit = replace(
        ask(platform, "m1", conversation="dm-1", kind="edit", posted_at=sent), mention_added=True
    )
    await intake.take(edit, store, platform, lambda: None, edit_window_s=240)
    await both_passes(store, make_runner())
    done = await turn(store, turn_id(platform.name, "workspace-1", "dm-1", "m1"))
    assert (done.event_kind, done.state, done.outcome) == ("edit", "posted", "ok")
    assert answer_post(platform).target == Target("dm-1", "m1")
    assert len(fake_loom.requests) == 1


@pytest.mark.parametrize(
    ("answered_s", "line"), [(0, ""), (90, "1 message was posted since you asked.")]
)
async def test_an_edit_s_late_line_counts_from_the_edit_not_from_its_message(
    store: Store,
    platform: MemoryPlatform,
    make_runner: Callable[..., Runner],
    answered_s: int,
    line: str,
) -> None:
    sent = datetime.now(UTC) - timedelta(seconds=100)
    edit = replace(
        ask(platform, "m1", conversation="dm-1", kind="edit", posted_at=sent), mention_added=True
    )
    await intake.take(edit, store, platform, lambda: None, edit_window_s=240)
    edited = (await turn(store, turn_id(platform.name, "workspace-1", "dm-1", "m1"))).created_at
    # One message between the message and its edit, and one after the edit.
    for key, offset_s in (("n1", -50), ("n2", 10)):
        ref = MessageRef("dm-1", key)
        platform.messages[ref] = message(
            ref, "member-1", "later", edited + timedelta(seconds=offset_s)
        )
    await both_passes(store, make_runner(clock=lambda: edited + timedelta(seconds=answered_s)))
    assert header_lines(answer_post(platform)) == ([line] if line else [])


@pytest.mark.parametrize("history_messages", [50, 1])
async def test_an_answer_delivered_to_the_asker_starts_with_the_question_and_a_follow_up_reads_both(
    store: Store,
    platform: MemoryPlatform,
    fake_loom: FakeLoom,
    make_runner: Callable[..., Runner],
    capsys: pytest.CaptureFixture[str],
    history_messages: int,
) -> None:
    private(platform)
    platform.now = lambda: at(5)
    asked = ("When are deploys frozen, and who approves an exception? " * 8)[:400]
    runner = make_runner(threads={"history_messages": history_messages})
    await put(
        store, platform, "m1", conversation="channel-1", thread_key="m1", kind="mention", text=asked
    )
    await both_passes(store, runner)
    answer = answer_post(platform)
    link = await platform.permalink(MessageRef("channel-1", "m1"))
    assert answer.target == Target(dm_conversation("member-1"), "")
    assert header_lines(answer) == [
        "> " + asked.strip()[:300] + "…",
        f"Original message ({link})",
    ]
    # A reply under the delivered answer is a follow-up of the question it answered.
    dm = dm_conversation("member-1")
    tid = await put(
        store,
        platform,
        "f1",
        conversation=dm,
        thread_key=answer.posted.key,
        text="And on holidays?",
        posted_at=at(60),
    )
    capsys.readouterr()  # the first question's lines
    await both_passes(store, runner)
    assert (await turn(store, tid)).state == "posted"
    *history, question = fake_loom.messages[-1]
    assert question == {"role": "user", "content": "And on holidays?"}
    lead = [
        {"role": "user", "content": asked, "speaker": "asker"},
        {"role": "assistant", "content": answer.text, "speaker": "assistant"},
    ]
    # Both always count among the history's messages; the answer is kept first.
    assert history == lead[-history_messages:]
    [used] = logged(capsys, "history_used")
    assert (used["turn_id"], used["read"]) == (tid, len(lead[-history_messages:]))


@pytest.mark.parametrize("failing", ["count_since", "permalink"])
async def test_a_failed_read_for_the_answer_s_first_lines_leaves_them_out_not_the_answer(
    store: Store,
    platform: MemoryPlatform,
    fake_loom: FakeLoom,
    make_runner: Callable[..., Runner],
    monkeypatch: pytest.MonkeyPatch,
    failing: str,
) -> None:
    async def refused(*args: Any, **kwargs: Any) -> Any:
        raise PlatformError("not_in_channel", retryable=False)

    monkeypatch.setattr(platform, failing, refused)
    private(platform)
    said(platform, "n1", "member-2", "later", 10, thread="")
    tid = await put(
        store, platform, "m1", conversation="channel-1", thread_key="m1", kind="mention"
    )
    await both_passes(store, make_runner(clock=lambda: at(90)))
    assert (await turn(store, tid)).state == "posted"
    header = header_lines(answer_post(platform))
    if failing == "count_since":
        # The question and its link alone.
        assert [line.split(" ")[0] for line in header] == [">", "Original"]
    else:
        assert header == ["1 message was posted since you asked."]

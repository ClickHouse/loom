"""A member's question in chat, from the mention to a cited, dated answer and the label
they give it, run in order in one test on each in-memory platform.

The answers are the assistant contract's streams the fake Loom replays; what another part
of Loom serves, `assistant.feedback.submit`, `stewardship.get` and `identity.members_in`,
is answered from its file under `fixtures/journeys/`, which Loom's suite holds to that
op's output model."""

from __future__ import annotations

import asyncio
import dataclasses
import json
from collections.abc import AsyncIterator, Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from conftest import READY, T0, eventually
from fake_loom import FakeLoom
from loom_chat_app import audience, progress
from loom_chat_app.adapters.base import ConversationInfo, MessageRef, PlatformEvent, Target
from loom_chat_app.adapters.testing import (
    MemoryPlatform,
    MemoryPost,
    dm_conversation,
    member,
    message,
)
from loom_chat_app.feedback import Feedback
from loom_chat_app.lifecycle import Runner
from loom_chat_app.loom_client import AnswerResult, AskRequest, Final, LoomEvent, Step
from loom_chat_app.store.base import Store

from core.turns import QUESTION, TTL, both_passes, put, turn

pytestmark = pytest.mark.parametrize("backend", ["embedded"], indirect=True)

FIXTURES = Path(__file__).parents[1] / "fixtures"
CASES = Path(__file__).parents[3] / "tests" / "fixtures" / "abstention_lines.json"
[PARITY] = [
    c for c in json.loads(CASES.read_text(encoding="utf-8"))["cases"] if c["id"] == "parity"
]
ANSWERED = "Deploys freeze from Friday noon [1]."
QUEUED = "I'll answer this after the current question."
STAFF = "group:staff"
# A follow-up's tokens: most of its prompt, the earlier exchange, read from the cache.
CACHED = {"cache_read": 180, "cache_write": 0, "input": 40, "output": 20, "reasoning": None}
WITHHELD = (
    "Some sources you can read were left out because not everyone here can read them. "
    "Ask me in a direct message to include them."
)


def journey(name: str) -> dict[str, Any]:
    held: dict[str, Any] = json.loads((FIXTURES / "journeys" / name).read_text(encoding="utf-8"))
    return held["answer"]


def conversation(platform: MemoryPlatform, name: str, kind: str, *members: str) -> None:
    platform.conversations[name] = ConversationInfo(kind, external=False)  # type: ignore[arg-type]
    platform.members_of[name] = ["member-1", *members]


async def ask(
    store: Store, platform: MemoryPlatform, runner: Runner, key: str, conversation: str, **kw: Any
) -> str:
    """A mention at the top of `conversation`, through both passes: the turn id."""
    kw = {"thread_key": key, "kind": "mention"} | kw
    tid = await put(store, platform, key, conversation=conversation, **kw)
    await both_passes(store, runner)
    return tid


def answers(platform: MemoryPlatform, conversation: str) -> list[MemoryPost]:
    return [
        p
        for p in platform.posts
        if p.payload.entry == "answer" and p.posted.conversation == conversation
    ]


def actions(post: MemoryPost) -> dict[str, str]:
    """The post's buttons, each action's value, as either platform renders them."""
    body = post.payload.body
    if "actions" in body:
        return dict(body["actions"])
    return {action: value for action, _, value in body.get("buttons", [])}


def click(platform: MemoryPlatform, post: MemoryPost, action: str, by: str) -> PlatformEvent:
    return PlatformEvent(
        "action",
        platform.name,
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
        value=actions(post)[action],
        trigger="trigger-1",
    )


def sent(platform: MemoryPlatform, values: dict[str, str], by: str) -> PlatformEvent:
    _, dialog = platform.dialogs[-1]
    return PlatformEvent(
        "dialog_submit",
        platform.name,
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


async def test_a_member_asks_in_a_conversation_and_gets_a_cited_dated_answer(
    store: Store,
    platform: MemoryPlatform,
    fake_loom: FakeLoom,
    make_runner: Callable[..., Runner],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Each step's label shows as it comes, with no wait between two updates.
    monkeypatch.setattr(progress, "PROGRESS_MIN_INTERVAL_S", 0.0)
    # The journey's questions are one person's, more than the default limit allows. A
    # public conversation is read under the workspace's group once a count found every
    # full member in it, and under `everyone` until then; an audience that names a group
    # needs an owner to alert.
    runner = make_runner(
        limits={"per_person": {"questions": 20}},
        audience={"workspace": STAFF},
        identity={"owner_contact": "owner-1"},
    )
    fake_loom.completion = {"feedback_recorded": True, "feedback_note_chars": 500}
    fake_loom.stewards["namespace"] = journey("stewardship_get.json")
    signalled: list[float] = []
    placed = platform.mark

    async def mark(ref: MessageRef, name: str) -> None:
        fake_loom.trace.append(f"mark:{name}")
        signalled.append(asyncio.get_running_loop().time())
        await placed(ref, name)

    monkeypatch.setattr(platform, "mark", mark)
    finals: list[AnswerResult] = []  # each answer the app read, whole
    paced = True  # the first question's steps each show before the next event comes
    streamed = runner.loom.answer

    def showing(text: str) -> Callable[[], bool]:
        return lambda: [u.text for u in platform.updates[-1:]] == [text]

    async def answer_of(req: AskRequest) -> AsyncIterator[LoomEvent]:
        async for event in streamed(req):
            if isinstance(event, Final):
                finals.append(event.answer)
            yield event
            if paced and isinstance(event, Step):
                # As from a stream slower than one update: a label still waiting when
                # the answer ends is dropped.
                await eventually(showing(progress.label_text(progress.label_of(event))))

    monkeypatch.setattr(runner.loom, "answer", answer_of)

    # A member mentions the app with a question in a public conversation; it is admitted.
    conversation(platform, "channel-1", "public", "member-2")
    asked_at = asyncio.get_running_loop().time()
    first = await turn(store, await ask(store, platform, runner, "m1", "channel-1"))
    assert (first.state, first.delivery) == ("posted", "thread")

    # The start mark lands before Loom's first event; the progress message reads the
    # stream's step labels.
    assert fake_loom.trace.index("mark:eyes") < fake_loom.trace.index("loom:first")
    labels = {"Searching documents", "Searching team-wiki", "Writing the answer"}
    shown_steps = [u.text for u in platform.updates][1:]
    assert set(shown_steps) <= labels and shown_steps[-1] == "Writing the answer"
    paced = False

    # The answer posts whole in the thread, its source numbered with its month and year,
    # with the feedback buttons.
    [answer] = answers(platform, "channel-1")
    assert answer.target == Target("channel-1", "m1")
    lines = answer.text.split("\n")
    assert ANSWERED in lines
    assert any(line.startswith("[1] Deploy handbook") and "Mar 2026" in line for line in lines)
    assert list(actions(answer)) == ["fb_up", "fb_down", "delete"]

    # A follow-up in the thread sends the first exchange as labelled history, and its
    # completion reports the cache read the Usage page shows.
    fake_loom.completion |= {"usage": CACHED}
    await put(
        store,
        platform,
        "m2",
        conversation="channel-1",
        thread_key="m1",
        kind="follow_up",
        text="And on holidays?",
        posted_at=datetime.now(UTC),
    )
    await both_passes(store, runner)
    *history, question = fake_loom.messages[-1]
    assert question == {"role": "user", "content": "And on holidays?"}
    assert [(m["role"], m["content"], m["speaker"]) for m in history] == [
        ("user", QUESTION, "asker"),
        ("assistant", answer.text, "assistant"),
    ]
    cached = [f.completion.usage.cache_read if f.completion else None for f in finals]
    assert cached == [0, CACHED["cache_read"]]

    # In a direct conversation, a chart question gets one upload and one chart message.
    fake_loom.charts = [json.loads((FIXTURES / "answers" / "chart.json").read_text())["chart"]]
    await put(store, platform, "m3", conversation="dm-1", thread_key="", kind="direct")
    await both_passes(store, runner)
    fake_loom.charts = []
    [file] = platform.files
    charted = [p for p in platform.posts if p.payload.entry == "chart_image"]
    assert [(p.posted.conversation, p.metadata["part"]) for p in charted] == [("dm-1", "chart")]

    # A question nothing indexed answers says what was and was not searched, and who
    # maintains the sources.
    replayed = fake_loom.events
    abstention = json.loads((FIXTURES / "answers" / "abstention.json").read_text())
    fake_loom.events = abstention
    conversation(platform, "channel-3", "public")
    await ask(store, platform, runner, "m4", "channel-3")
    fake_loom.events = replayed
    [abstained] = answers(platform, "channel-3")
    shown = abstained.text.split("\n")
    expected = [PARITY["lines"]["searched"], *PARITY["lines"]["not_searched"]]
    assert [s for s in shown if s.startswith(("Searched:", "Not searched:"))] == expected
    assert "Maintained by handbook-owner@example.com." in shown

    # A thumbs-down records `unsure` acting for the voter and opens the dialog; `wrong`
    # with a note is sent as such.
    votes = Feedback(runner)
    await votes.handle(click(platform, answer, "fb_down", "member-2"))
    await votes.handle(sent(platform, {"choice": "wrong", "note": "Fridays from noon"}, "member-2"))
    submitted = [
        (body["label"], body.get("note"), headers["X-Loom-On-Behalf-Of"])
        for body, headers in fake_loom.feedback_asked
    ]
    assert submitted == [
        ("unsure", None, "member-2@example.com"),
        ("wrong", "Fridays from noon", "member-2@example.com"),
    ]
    run_id = json.loads(actions(answer)["fb_down"])["r"]
    assert fake_loom.labels == {(run_id, "member-2@example.com"): "wrong"}

    # A second question while the first is held is told so, and answered after it.
    conversation(platform, "channel-4", "public")
    root = {"conversation": "channel-4", "thread_key": "m5", "kind": "follow_up"}
    root_ref = MessageRef("channel-4", "m5")
    platform.messages[root_ref] = message(root_ref, "member-2", "Who owns deploys?", T0)
    await put(store, platform, "m6", text="First?", posted_at=T0, **root)
    await put(store, platform, "m7", text="Second?", posted_at=T0 + timedelta(seconds=1), **root)
    for _ in range(2):
        admitting = await store.pick_stored(runner.holder, TTL)
        assert admitting is not None
        await runner.run_turn(admitting)
    queued = [p for p in platform.posts if p.text == QUEUED]
    assert [p.target for p in queued] == [Target("channel-4", "m5")]
    while (answering := await store.pick(runner.holder, TTL)) is not None:
        await runner.run_turn(answering)
    assert fake_loom.questions[-2:] == ["First?", "Second?"]

    # The group count asks Loom whether the workspace's full members are all in the
    # group, and Loom says they are.
    platform.people = {p: member(p) for p in ("member-1", "member-2", "member-3")}
    fake_loom.members_answer = journey("members_in.json")
    directory = audience.Directory(platform, runner.cfg.audience)
    count = audience.GroupCheck(
        runner.cfg.audience, store, directory, runner.loom, holder=runner.holder
    )
    await count.run(STAFF, request_id="req-count")
    assert [(b["group"], b["persons"]) for b in fake_loom.members_asked] == [
        (STAFF, [f"{p}@example.com" for p in platform.people])
    ]
    groups = await count.states()
    runner.readiness = lambda: dataclasses.replace(READY, groups=groups)

    # A member asks where not everyone may read every source: the request carries the
    # conversation's audience, the thread holds only that answer, and the member alone is
    # pointed to a direct message.
    conversation(platform, "channel-5", "public", "member-3")
    fake_loom.coverage = {"complete": True, "legs": [], "withheld": {"audience": 2}}
    await ask(store, platform, runner, "m8", "channel-5")
    fake_loom.coverage = None
    assert fake_loom.options[-1]["audience"] == STAFF
    in_five = [
        (p.payload.entry, p.private_to)
        for p in platform.posts
        if p.posted.conversation == "channel-5"
    ]
    assert in_five == [("answer", ""), ("withheld_for_audience", "member-1")]
    assert [p.text for p in platform.posts if p.payload.entry == "withheld_for_audience"] == [
        WITHHELD
    ]

    # With a guest in the conversation, the answer arrives in a direct message quoting the
    # question, and a reply under it sends the same history.
    conversation(platform, "channel-6", "public", "guest-1")
    platform.people["guest-1"] = member("guest-1", is_guest=True)
    guarded = await turn(store, await ask(store, platform, runner, "m9", "channel-6"))
    assert guarded.delivery == "asker"
    dm = dm_conversation("member-1")
    [delivered] = [a for a in answers(platform, dm) if a.target == Target(dm, "")]
    assert delivered.text.startswith("> " + QUESTION)
    await put(
        store,
        platform,
        "m10",
        conversation=dm,
        thread_key=delivered.posted.key,
        kind="direct",
        text="And on holidays?",
        posted_at=datetime.now(UTC),
    )
    await both_passes(store, runner)
    *history, _ = fake_loom.messages[-1]
    assert [(m["role"], m["content"]) for m in history] == [
        ("user", QUESTION),
        ("assistant", delivered.text),
    ]

    # The thread holds a cited, dated answer, the first signal came within 3 s of the
    # event, and the abstention said what was and was not searched.
    assert ANSWERED in answers(platform, "channel-1")[0].text.split("\n")
    assert signalled[0] - asked_at < 3
    assert [s for s in shown if s.startswith(("Searched:", "Not searched:"))] == expected
    assert file.posted.conversation == ""

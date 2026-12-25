"""Each conversation is answered under its audience: a mapped private conversation whose
members are all in its group in its thread, every other restricted one to the asker
alone in a direct message with a pointer in the conversation. An answer Loom did not read
for the audience asked for is never posted, and a note tells the asker what the audience
left out."""

from __future__ import annotations

import dataclasses
from collections import Counter
from collections.abc import Callable
from typing import Any

import pytest
from conftest import Backend, ask
from fake_loom import ABSENT, FakeLoom
from loom_chat_app import intake, metrics
from loom_chat_app.adapters.base import ConversationInfo, ConversationRef, PlatformError, Target
from loom_chat_app.adapters.testing import MemoryPlatform, dm_conversation, member
from loom_chat_app.lifecycle import Runner
from loom_chat_app.readiness import Failure, State
from loom_chat_app.store.base import Store, Turn, turn_id

from core.turns import TTL, both_passes, put, turn

pytestmark = pytest.mark.parametrize("backend", ["embedded"], indirect=True)

MAPPED = {"map": {"channel-1": "group:eng"}}
OWNER = {"email_domains": ["example.com"], "owner_contact": "owner-1"}
THREAD = Target("channel-1", "m1")
DM = Target.dm("member-1")
WITHHELD = {"complete": True, "legs": [], "withheld": {"audience": 2}}

NOT_READY = State(0.0, (Failure("loom_not_ready"),), (), ("handbook",))


@pytest.fixture
def counted(monkeypatch: pytest.MonkeyPatch) -> Counter[str]:
    """The audience counters, by name, added during the test."""
    seen: Counter[str] = Counter()

    class Recorder:
        def __init__(self, name: str) -> None:
            self.name = name

        def add(self, amount: int, attributes: dict[str, str] | None = None) -> None:
            seen[self.name] += amount

    for name in ("AUDIENCE_MAP_FALLBACK", "AUDIENCE_MISMATCH", "WITHHELD_NOTES"):
        monkeypatch.setattr(metrics, name, Recorder(name))
    return seen


def in_channel(platform: MemoryPlatform, kind: str, *members: str) -> None:
    platform.conversations["channel-1"] = ConversationInfo(kind, external=False)  # type: ignore[arg-type]
    platform.members_of["channel-1"] = ["member-1", *members]


async def mention(store: Store, platform: MemoryPlatform, runner: Runner) -> Turn:
    tid = await put(store, platform, conversation="channel-1", thread_key="m1", kind="mention")
    await both_passes(store, runner)
    return await turn(store, tid)


def placed(platform: MemoryPlatform) -> list[tuple[str, Target, str]]:
    return [(p.payload.entry, p.target, p.private_to) for p in platform.posts]


async def test_a_mapped_conversation_whose_members_are_in_its_group_is_answered_in_it(
    store: Store, platform: MemoryPlatform, fake_loom: FakeLoom, make_runner: Callable[..., Runner]
) -> None:
    in_channel(platform, "private", "member-2")
    fake_loom.members["group:eng"] = {"member-1@example.com", "member-2@example.com"}
    done = await mention(store, platform, make_runner(identity=OWNER, audience=MAPPED))
    assert (done.state, done.outcome, done.delivery) == ("posted", "ok", "thread")
    assert placed(platform) == [("answer", THREAD, "")]
    assert fake_loom.options[-1]["audience"] == "group:eng"
    # One check, kept for both passes and the check before the answer is posted.
    [asked] = fake_loom.members_asked
    assert asked["persons"] == ["member-1@example.com", "member-2@example.com"]


async def test_a_mapped_conversation_with_a_member_outside_its_group_answers_the_asker(
    store: Store,
    platform: MemoryPlatform,
    fake_loom: FakeLoom,
    make_runner: Callable[..., Runner],
    counted: Counter[str],
) -> None:
    in_channel(platform, "private", "member-2")
    fake_loom.members["group:eng"] = {"member-1@example.com"}
    done = await mention(store, platform, make_runner(identity=OWNER, audience=MAPPED))
    assert (done.state, done.delivery) == ("posted", "asker")
    [answer, pointer] = platform.posts
    assert (answer.payload.entry, answer.target, answer.payload.place) == ("answer", DM, "dm")
    assert (pointer.payload.entry, pointer.target) == ("delivered_pointer", THREAD)
    assert pointer.private_to == "member-1"
    assert (done.dm_conversation, done.dm_message_key) == (
        dm_conversation("member-1"),
        answer.posted.key,
    )
    assert "audience" not in fake_loom.options[-1]
    assert counted["AUDIENCE_MAP_FALLBACK"] == 1


async def test_a_public_conversation_the_map_lists_is_read_for_the_workspace(
    store: Store,
    platform: MemoryPlatform,
    fake_loom: FakeLoom,
    make_runner: Callable[..., Runner],
    counted: Counter[str],
) -> None:
    in_channel(platform, "public", "member-2")
    done = await mention(store, platform, make_runner(identity=OWNER, audience=MAPPED))
    assert (done.state, done.delivery) == ("posted", "thread")
    assert fake_loom.options[-1]["audience"] == "everyone"
    assert fake_loom.members_asked == []
    assert counted["AUDIENCE_MAP_FALLBACK"] == 1


async def test_a_question_carries_the_namespaces_the_config_names(
    store: Store, platform: MemoryPlatform, fake_loom: FakeLoom, make_runner: Callable[..., Runner]
) -> None:
    in_channel(platform, "public")
    done = await mention(store, platform, make_runner(loom={"namespaces": ["eng"]}))
    assert (done.state, done.delivery) == ("posted", "thread")
    assert fake_loom.options[-1]["namespaces"] == ["eng"]
    assert fake_loom.options[-1]["audience"] == "everyone"


async def test_a_guest_in_the_conversation_sends_the_answer_to_the_asker_alone(
    store: Store, platform: MemoryPlatform, fake_loom: FakeLoom, make_runner: Callable[..., Runner]
) -> None:
    in_channel(platform, "public", "guest-1")
    platform.people["guest-1"] = member("guest-1", is_guest=True)
    done = await mention(store, platform, make_runner())
    assert (done.state, done.delivery) == ("posted", "asker")
    assert [(e, t) for e, t, _ in placed(platform)] == [
        ("answer", DM),
        ("delivered_pointer", THREAD),
    ]
    assert "audience" not in fake_loom.options[-1]


async def test_a_conversation_whose_members_cannot_be_read_is_refused_before_loom(
    store: Store,
    platform: MemoryPlatform,
    fake_loom: FakeLoom,
    make_runner: Callable[..., Runner],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    in_channel(platform, "public")

    async def unread(ref: ConversationRef) -> list[str]:
        raise PlatformError("internal_error", retryable=False)

    monkeypatch.setattr(platform, "members", unread)
    done = await mention(store, platform, make_runner())
    assert (done.state, done.outcome, done.reason) == ("failed", "refused", "conversation_lookup")
    assert placed(platform) == [("check_failed", THREAD, "member-1")]
    assert fake_loom.requests == []


@pytest.mark.parametrize(
    "echo",
    [
        {"audience": "public"},
        {"audience": ABSENT},
        {"namespaces_read": ["handbook", "payroll"]},
    ],
    ids=["other_audience", "no_echo", "outside_the_set"],
)
async def test_an_answer_not_read_for_the_audience_asked_for_is_never_posted(
    store: Store,
    platform: MemoryPlatform,
    fake_loom: FakeLoom,
    make_runner: Callable[..., Runner],
    counted: Counter[str],
    echo: dict[str, Any],
) -> None:
    in_channel(platform, "public")
    fake_loom.echo = echo
    done = await mention(store, platform, make_runner())
    assert (done.state, done.outcome, done.reason) == ("failed", "error", "audience_echo")
    assert placed(platform) == [("unavailable", THREAD, "")]
    assert counted["AUDIENCE_MISMATCH"] == 1


async def test_what_the_audience_left_out_is_told_to_the_asker_beside_the_answer(
    store: Store,
    platform: MemoryPlatform,
    fake_loom: FakeLoom,
    make_runner: Callable[..., Runner],
    counted: Counter[str],
) -> None:
    in_channel(platform, "public")
    fake_loom.coverage = WITHHELD
    done = await mention(store, platform, make_runner())
    assert done.state == "posted"
    assert placed(platform) == [
        ("answer", THREAD, ""),
        ("withheld_for_audience", THREAD, "member-1"),
    ]
    assert counted["WITHHELD_NOTES"] == 1


async def test_an_answer_sent_to_the_asker_carries_the_note_in_its_thread(
    store: Store, platform: MemoryPlatform, fake_loom: FakeLoom, make_runner: Callable[..., Runner]
) -> None:
    in_channel(platform, "private")
    fake_loom.coverage = {"withheld": {"label": 1}}
    await mention(store, platform, make_runner())
    answer, note, pointer = platform.posts
    assert answer.target == DM
    beside = Target(answer.posted.conversation, answer.posted.key)
    assert (note.payload.entry, note.target, note.private_to) == (
        "withheld_for_audience",
        beside,
        "",
    )
    assert (pointer.payload.entry, pointer.target) == ("delivered_pointer", THREAD)


async def test_a_direct_conversation_gets_no_note_of_what_was_left_out(
    store: Store, platform: MemoryPlatform, fake_loom: FakeLoom, make_runner: Callable[..., Runner]
) -> None:
    fake_loom.coverage = WITHHELD
    tid = await put(store, platform)
    await both_passes(store, make_runner())
    assert (await turn(store, tid)).delivery == "thread"
    assert [p.payload.entry for p in platform.posts] == ["answer"]
    assert "audience" not in fake_loom.options[-1]


async def test_a_conversation_changed_between_the_passes_ends_the_turn_unanswered(
    store: Store, platform: MemoryPlatform, fake_loom: FakeLoom, make_runner: Callable[..., Runner]
) -> None:
    in_channel(platform, "private")
    tid = await put(store, platform, conversation="channel-1", thread_key="m1", kind="mention")
    admitting = await store.pick_stored("replica-a", TTL)
    assert admitting is not None
    await make_runner().run_turn(admitting)
    assert (await turn(store, tid)).delivery == "asker"
    # Made public before the answering pass: the answer would go to the conversation.
    platform.conversations["channel-1"] = ConversationInfo("public", external=False)
    answering = await store.pick("replica-b", TTL)
    assert answering is not None
    await make_runner("replica-b").run_turn(answering)
    done = await turn(store, tid)
    assert (done.state, done.outcome, done.reason) == ("failed", "error", "audience_changed")
    assert [(e, t) for e, t, _ in placed(platform)] == [
        ("unavailable", DM),
        ("delivered_pointer", THREAD),
    ]
    assert fake_loom.requests == []


async def test_a_replica_not_ready_refuses_under_its_check_not_as_a_changed_conversation(
    store: Store,
    platform: MemoryPlatform,
    fake_loom: FakeLoom,
    make_runner: Callable[..., Runner],
    capsys: pytest.CaptureFixture[str],
) -> None:
    in_channel(platform, "private", "member-2")
    fake_loom.members["group:eng"] = {"member-1@example.com", "member-2@example.com"}
    tid = await put(store, platform, conversation="channel-1", thread_key="m1", kind="mention")
    admitting = await store.pick_stored("replica-a", TTL)
    assert admitting is not None
    await make_runner(identity=OWNER, audience=MAPPED).run_turn(admitting)
    assert (await turn(store, tid)).delivery == "thread"
    # The answering replica makes no membership check while it is not ready.
    answering = await store.pick("replica-b", TTL)
    assert answering is not None
    not_ready = make_runner(
        "replica-b", identity=OWNER, audience=MAPPED, readiness=lambda: NOT_READY
    )
    await not_ready.run_turn(answering)
    done = await turn(store, tid)
    assert (done.state, done.outcome, done.reason) == ("failed", "error", "loom_not_ready")
    assert placed(platform) == [("unavailable", THREAD, "")]
    assert "not_ready_refusal" in capsys.readouterr().err
    assert fake_loom.requests == []


async def test_a_private_conversation_answered_to_the_asker_reads_no_member(
    store: Store,
    platform: MemoryPlatform,
    fake_loom: FakeLoom,
    make_runner: Callable[..., Runner],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    in_channel(platform, "private", "member-2")

    async def unread(ref: ConversationRef) -> list[str]:
        raise PlatformError("internal_error", retryable=False)

    monkeypatch.setattr(platform, "members", unread)
    done = await mention(store, platform, make_runner())
    assert (done.state, done.delivery) == ("posted", "asker")
    assert [(e, t) for e, t, _ in placed(platform)] == [
        ("answer", DM),
        ("delivered_pointer", THREAD),
    ]


async def test_an_automation_in_a_conversation_answered_to_the_asker_is_skipped(
    store: Store, platform: MemoryPlatform, fake_loom: FakeLoom, make_runner: Callable[..., Runner]
) -> None:
    in_channel(platform, "private")
    platform.people["bot-user"] = member("bot-user", email="", is_bot=True, bot_id="B1")
    e = dataclasses.replace(
        ask(platform, "m1", requester="bot-user", thread_key="m1", kind="mention"),
        from_bot=True,
        bot_id="B1",
    )
    await intake.take(e, store, platform, lambda: None, automations={"B1"})
    tid = turn_id(e.platform, e.workspace, e.conversation, e.key)
    await both_passes(store, make_runner(identity={"automations": ["B1"]}))
    done = await turn(store, tid)
    # A bot cannot be sent a direct message, and the conversation may not read the answer.
    assert (done.state, done.outcome, done.reason) == ("failed", "skipped", "automation_restricted")
    assert platform.posts == [] and fake_loom.requests == []


async def test_a_resumed_turn_finds_the_answer_it_sent_to_the_asker(
    store: Store,
    backend: Backend,
    platform: MemoryPlatform,
    fake_loom: FakeLoom,
    make_runner: Callable[..., Runner],
) -> None:
    in_channel(platform, "private")
    tid = await put(store, platform, conversation="channel-1", thread_key="m1", kind="mention")
    assert await store.pick_stored("replica-gone", TTL) is not None
    # The earlier attempt sent the answer and recorded where it landed, then stopped.
    sent = await make_runner("replica-gone").post(
        await turn(store, tid),
        DM,
        "answer",
        {"answer": "Fridays.", "omitted": "", "sources": ""},
        part="answer",
        place="dm",
    )
    assert sent is not None
    assert await store.set_delivery(tid, "replica-gone", "asker", dm_conversation=sent.conversation)
    await backend.lapse_leases()
    assert await store.reap(max_attempts=5) == [(tid, "stored")]
    again = await store.pick_stored("replica-a", TTL)
    assert again is not None
    await make_runner().run_turn(again)
    done = await turn(store, tid)
    assert (done.state, done.reason) == ("posted", "found_post")
    assert len(platform.posts) == 1 and fake_loom.requests == []

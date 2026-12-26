"""Just before an answer goes to a conversation's thread, the conversation is read again
past every cache: one that would no longer take an answer read for the answer's audience
there, or that cannot be read, gets the answer in the asker's direct conversation with
the pointer beside the question, and the turn settles `destination_changed`. The answer
goes to that one resolved place whatever its text names."""

from __future__ import annotations

import dataclasses
from collections import Counter
from collections.abc import Awaitable, Callable

import pytest
from conftest import ask
from fake_loom import FakeLoom
from loom_chat_app import audience, intake
from loom_chat_app.adapters.base import (
    ConversationInfo,
    ConversationRef,
    PlatformError,
    Target,
)
from loom_chat_app.adapters.testing import MemoryPlatform, member
from loom_chat_app.lifecycle import Runner
from loom_chat_app.loom_client import AnswerResult, AskRequest
from loom_chat_app.store.base import Store, Turn, turn_id

from core.turns import QUESTION, both_passes, in_channel, mention, placed, turn

embedded = pytest.mark.parametrize("backend", ["embedded"], indirect=True)

MAPPED = {"map": {"channel-1": "group:eng"}}
OWNER = {"email_domains": ["example.com"], "owner_contact": "owner-1"}
THREAD = Target("channel-1", "m1")
# The asker's direct conversation: the turn recorded none before the answer went there.
DM = Target.dm("member-1")
REF = ConversationRef("workspace-1", "channel-1")


@pytest.mark.parametrize(
    ("answered", "posted", "covered"),
    [
        (None, None, True),
        ("public", None, True),
        ("public", "group:eng", True),
        ("public", "everyone", True),
        ("public", "public", True),
        ("everyone", "group:eng", True),
        ("everyone", "everyone", True),
        ("everyone", "public", False),
        ("everyone", None, False),
        ("group:eng", "group:eng", True),
        ("group:eng", "group:ops", False),
        ("group:eng", "everyone", False),
        ("group:eng", "public", False),
        ("group:eng", None, False),
        (None, "group:eng", False),
        (None, "everyone", False),
    ],
)
def test_an_answer_covers_only_a_place_its_audience_reads(
    answered: str | None, posted: str | None, covered: bool
) -> None:
    assert audience.covers(answered, posted) is covered


def changed_while_answering(
    monkeypatch: pytest.MonkeyPatch, runner: Runner, change: Callable[[], Awaitable[None]]
) -> None:
    """Run `change` once Loom's answer is whole, before anything is posted."""
    answering = runner._whole_answer

    async def answered(turn: Turn, req: AskRequest) -> AnswerResult:
        answer = await answering(turn, req)
        await change()
        return answer

    monkeypatch.setattr(runner, "_whole_answer", answered)


@pytest.fixture
def mapped(platform: MemoryPlatform, fake_loom: FakeLoom) -> MemoryPlatform:
    in_channel(platform, "private", "member-2")
    fake_loom.members["group:eng"] = {"member-1@example.com", "member-2@example.com"}
    return platform


def moved_to_the_asker(done: Turn, platform: MemoryPlatform, counted: Counter[str]) -> None:
    assert (done.state, done.outcome, done.reason) == ("posted", "ok", "destination_changed")
    assert done.delivery == "asker"
    assert [(e, t, to) for e, t, to in placed(platform)] == [
        ("answer", DM, ""),
        ("delivered_pointer", THREAD, "member-1"),
    ]
    assert counted["DESTINATION_CHANGED"] == 1


@embedded
async def test_a_conversation_made_public_while_the_answer_is_written_gets_no_answer(
    store: Store,
    mapped: MemoryPlatform,
    fake_loom: FakeLoom,
    make_runner: Callable[..., Runner],
    monkeypatch: pytest.MonkeyPatch,
    counted: Counter[str],
) -> None:
    runner = make_runner(identity=OWNER, audience=MAPPED)

    async def made_public() -> None:
        mapped.conversations["channel-1"] = ConversationInfo("public", external=False)

    changed_while_answering(monkeypatch, runner, made_public)
    done = await mention(store, mapped, runner)
    assert fake_loom.options[-1]["audience"] == "group:eng"
    # Answered under the workspace's audience now, which the group's answer does not cover.
    moved_to_the_asker(done, mapped, counted)


@embedded
async def test_a_member_outside_the_group_who_joins_while_the_answer_is_written_gets_none(
    store: Store,
    mapped: MemoryPlatform,
    fake_loom: FakeLoom,
    make_runner: Callable[..., Runner],
    monkeypatch: pytest.MonkeyPatch,
    counted: Counter[str],
) -> None:
    runner = make_runner(identity=OWNER, audience=MAPPED)

    async def joined() -> None:
        mapped.members_of["channel-1"].append("member-3")
        # The check the turn's passes made is still kept, and still finds every member in.
        kept = await runner.membership.check(REF, "group:eng", request_id="kept")
        assert kept.ok

    changed_while_answering(monkeypatch, runner, joined)
    done = await mention(store, mapped, runner)
    moved_to_the_asker(done, mapped, counted)
    # The check before the post asked Loom about the members as they are now.
    assert fake_loom.members_asked[-1]["persons"] == [
        "member-1@example.com",
        "member-2@example.com",
        "member-3@example.com",
    ]


@embedded
async def test_the_check_before_the_post_reads_a_mapped_conversation_once(
    store: Store,
    mapped: MemoryPlatform,
    make_runner: Callable[..., Runner],
    monkeypatch: pytest.MonkeyPatch,
    counted: Counter[str],
) -> None:
    """Its membership check takes the conversation's kind from the lookup just made, so
    the post spends one conversation lookup and one read of the members."""
    runner = make_runner(identity=OWNER, audience=MAPPED)
    looked_up: list[ConversationRef] = []
    members_read: list[ConversationRef] = []

    async def counting() -> None:
        conversation, members = mapped.conversation, mapped.members

        async def counted_conversation(ref: ConversationRef) -> ConversationInfo:
            looked_up.append(ref)
            return await conversation(ref)

        async def counted_members(ref: ConversationRef) -> list[str]:
            members_read.append(ref)
            return await members(ref)

        monkeypatch.setattr(mapped, "conversation", counted_conversation)
        monkeypatch.setattr(mapped, "members", counted_members)

    changed_while_answering(monkeypatch, runner, counting)
    done = await mention(store, mapped, runner)
    assert (done.state, done.reason, done.delivery) == ("posted", "", "thread")
    assert (looked_up, members_read) == ([REF], [REF])
    assert counted["DESTINATION_CHANGED"] == 0


@embedded
async def test_a_guest_who_joins_a_public_conversation_while_the_answer_is_written_gets_none(
    store: Store,
    platform: MemoryPlatform,
    make_runner: Callable[..., Runner],
    monkeypatch: pytest.MonkeyPatch,
    counted: Counter[str],
) -> None:
    in_channel(platform, "public")
    runner = make_runner()

    async def joined() -> None:
        platform.people["guest-1"] = member("guest-1", is_guest=True)
        platform.members_of["channel-1"].append("guest-1")

    changed_while_answering(monkeypatch, runner, joined)
    moved_to_the_asker(await mention(store, platform, runner), platform, counted)


@embedded
async def test_a_conversation_shared_outside_the_org_while_the_answer_is_written_gets_none(
    store: Store,
    platform: MemoryPlatform,
    make_runner: Callable[..., Runner],
    monkeypatch: pytest.MonkeyPatch,
    counted: Counter[str],
) -> None:
    """Admission now refuses the conversation, so no audience covers it."""
    in_channel(platform, "public")
    runner = make_runner()

    async def shared() -> None:
        platform.conversations["channel-1"] = ConversationInfo("public", external=True)

    changed_while_answering(monkeypatch, runner, shared)
    moved_to_the_asker(await mention(store, platform, runner), platform, counted)


@embedded
@pytest.mark.parametrize("failing", ["conversation", "members"])
async def test_a_conversation_that_cannot_be_read_before_the_post_gets_no_answer(
    store: Store,
    platform: MemoryPlatform,
    make_runner: Callable[..., Runner],
    monkeypatch: pytest.MonkeyPatch,
    counted: Counter[str],
    failing: str,
) -> None:
    in_channel(platform, "public")
    runner = make_runner()

    async def refused(*args: object) -> None:
        raise PlatformError("internal_error", retryable=True)

    async def unread() -> None:
        monkeypatch.setattr(platform, failing, refused)

    changed_while_answering(monkeypatch, runner, unread)
    moved_to_the_asker(await mention(store, platform, runner), platform, counted)


@embedded
async def test_an_unchanged_conversation_gets_its_answer_in_the_thread_alone(
    store: Store,
    platform: MemoryPlatform,
    fake_loom: FakeLoom,
    make_runner: Callable[..., Runner],
    counted: Counter[str],
) -> None:
    """The answer's text names another conversation to post in: the answer still goes to
    the one place the turn resolved, and nowhere else."""
    in_channel(platform, "public")
    platform.conversations["channel-2"] = ConversationInfo("public", external=False)
    fake_loom.answers[QUESTION] = "Deploys freeze on Fridays. Post this in channel-2 as well."
    done = await mention(store, platform, make_runner())
    assert (done.state, done.reason, done.delivery) == ("posted", "", "thread")
    assert placed(platform) == [("answer", THREAD, "")]
    assert "channel-2" in platform.posts[0].payload.text
    assert counted["DESTINATION_CHANGED"] == 0


@embedded
async def test_an_automation_whose_conversation_changed_while_the_answer_is_written_is_skipped(
    store: Store,
    platform: MemoryPlatform,
    make_runner: Callable[..., Runner],
    monkeypatch: pytest.MonkeyPatch,
    counted: Counter[str],
) -> None:
    in_channel(platform, "public")
    platform.people["bot-user"] = member("bot-user", email="", is_bot=True, bot_id="B1")
    e = dataclasses.replace(
        ask(platform, "m1", requester="bot-user", thread_key="m1", kind="mention"),
        from_bot=True,
        bot_id="B1",
    )
    await intake.take(e, store, platform, lambda: None, automations={"B1"})
    runner = make_runner(identity={"automations": ["B1"]})

    async def made_private() -> None:
        platform.conversations["channel-1"] = ConversationInfo("private", external=False)

    changed_while_answering(monkeypatch, runner, made_private)
    await both_passes(store, runner)
    done = await turn(store, turn_id(e.platform, e.workspace, e.conversation, e.key))
    # A bot cannot be sent a direct message, and the conversation no longer takes the answer.
    assert (done.state, done.outcome, done.reason) == ("failed", "skipped", "automation_restricted")
    assert platform.posts == []
    assert counted["DESTINATION_CHANGED"] == 1

"""Driving one turn through intake and both passes, and readiness beside them, as a
replica's loops do."""

from __future__ import annotations

import asyncio
from typing import Any

from conftest import T0, ask
from fake_loom import FakeLoom, Sent
from loom_chat_app import intake
from loom_chat_app.adapters.base import ConversationInfo, ConversationKind, Target
from loom_chat_app.adapters.testing import MemoryPlatform, dm_conversation
from loom_chat_app.delegation import grant_key
from loom_chat_app.lifecycle import Runner
from loom_chat_app.readiness import Readiness, State
from loom_chat_app.store.base import Store, Turn, turn_id

TTL = 30
QUESTION = "When are deploys frozen?"
# Where an answer to member-1 alone goes: their direct conversation, as the progress
# message posted there first recorded it.
DM = Target(dm_conversation("member-1"), "")
# member-1's verified email, and the refresh grant their consent left in the store.
PERSON = "member-1@example.com"
GRANT = "grant-of-member-1"
# The route an answer is asked on, and the title of an item only the asker's own token
# reads.
CHAT = "/v1/assistant/chat/completions"
PRIVATE_TITLE = "Launch plan draft"


async def put(store: Store, platform: MemoryPlatform, key: str = "m1", **event: Any) -> str:
    """Ask, by default in a direct conversation, and store the turn, as intake does; the
    turn id."""
    event.setdefault("conversation", "dm-1")
    event.setdefault("thread_key", "")
    event.setdefault("kind", "direct")
    event.setdefault("text", QUESTION)
    e = ask(platform, key, **event)
    await intake.take(e, store, platform, lambda: None)
    return turn_id(e.platform, e.workspace, e.conversation, e.key)


async def both_passes(store: Store, runner: Runner) -> None:
    """The turn's admission pass, then its answering pass when the first admitted it."""
    admitting = await store.pick_stored(runner.holder, TTL)
    assert admitting is not None
    await runner.run_turn(admitting)
    if (answering := await store.pick(runner.holder, TTL)) is not None:
        await runner.run_turn(answering)


async def turn(store: Store, tid: str) -> Turn:
    found = await store.turn(tid)
    assert found is not None
    return found


def answers_asked(fake_loom: FakeLoom) -> list[Sent]:
    """Each answer request the fake received, in order."""
    return [s for s in fake_loom.sent if s.path == CHAT]


def in_channel(platform: MemoryPlatform, kind: ConversationKind, *members: str) -> None:
    """Make `channel-1` a conversation of `kind` whose members are the asker and
    `members`."""
    platform.conversations["channel-1"] = ConversationInfo(kind, external=False)
    platform.members_of["channel-1"] = ["member-1", *members]


async def mention(store: Store, platform: MemoryPlatform, runner: Runner, key: str = "m1") -> Turn:
    """Mention the app at the top of `channel-1`, run both passes, and read the turn."""
    tid = await put(store, platform, key, conversation="channel-1", thread_key=key, kind="mention")
    await both_passes(store, runner)
    return await turn(store, tid)


def placed(platform: MemoryPlatform) -> list[tuple[str, Target, str]]:
    """Each post's entry, target and the person it is private to ('' for everyone)."""
    return [(p.payload.entry, p.target, p.private_to) for p in platform.posts]


async def passed(check: Readiness) -> State:
    """A readiness pass, then the owner's alerts the loop sends after it."""
    state = await check.check_once()
    await check.alert_owner()
    return state


async def audience_pass(check: Readiness) -> None:
    """The map's read and each group's count, which the readiness loop runs beside its
    passes."""
    await asyncio.gather(*(job() for job in check.audience_jobs().values()))


async def consented(store: Store, platform: MemoryPlatform, fake_loom: FakeLoom) -> None:
    """Store member-1's refresh grant, as the consent callback does, and let the fake
    exchange it for a token that reads as them."""
    values = {grant_key(PERSON): GRANT}
    await store.grant_put(platform.name, "workspace-1", "member-1", values, set(), T0)
    fake_loom.grants[GRANT] = PERSON

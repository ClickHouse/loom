"""Driving one turn through intake and both passes, as a replica's loops do."""

from __future__ import annotations

from typing import Any

from conftest import ask
from loom_chat_app import intake
from loom_chat_app.adapters.testing import MemoryPlatform
from loom_chat_app.lifecycle import Runner
from loom_chat_app.store.base import Store, Turn, turn_id

TTL = 30
QUESTION = "When are deploys frozen?"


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

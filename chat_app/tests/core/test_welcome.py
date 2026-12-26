"""A new conversation in the agent view gets the suggested prompts and the welcome, once,
with no Loom call and no turn."""

from __future__ import annotations

from collections.abc import Callable

import pytest
from conftest import eventually
from fake_loom import FakeLoom
from loom_chat_app import intake
from loom_chat_app.adapters.base import PlatformError, Prompt, Target, ThreadRef
from loom_chat_app.adapters.testing import MemoryPlatform
from loom_chat_app.lifecycle import Runner
from loom_chat_app.renderer import ir
from loom_chat_app.store.base import Store

from core.catalogs import conversation_started, lines

pytestmark = pytest.mark.parametrize("backend", ["embedded"], indirect=True)

PROMPTS = [
    {"title": "Deploys", "message": "When are deploys frozen?"},
    {"title": "On call", "message": "Who is on call this week?"},
    {"title": "Expenses", "message": "How do I file an expense?"},
    {"title": "Holidays", "message": "Which days are company holidays?"},
]


async def test_a_new_conversation_gets_the_prompts_and_one_welcome(
    platform: MemoryPlatform, fake_loom: FakeLoom, make_runner: Callable[..., Runner]
) -> None:
    runner = make_runner(ui={"suggested_prompts": PROMPTS})
    started = conversation_started(platform)
    await runner.home.conversation_started(started)
    await runner.home.conversation_started(started)
    assert platform.prompts == [(ThreadRef("dm-1", "t1"), tuple(Prompt(**p) for p in PROMPTS))]
    [post] = platform.posts
    assert isinstance(post.payload, ir.Rendered)
    assert (post.payload.entry, post.target) == ("welcome", Target("dm-1", "t1"))
    assert lines(post.text) == (
        "Ask me about your organisation's sources. I answer with dated citations."
    )
    assert post.metadata == {"type": "loom_answer", "run_id": "", "turn_id": "", "part": "note"}
    assert (fake_loom.ops, fake_loom.who_asked) == ([], [])


async def test_with_no_prompts_configured_none_are_offered(
    platform: MemoryPlatform, fake_loom: FakeLoom, make_runner: Callable[..., Runner]
) -> None:
    await make_runner().home.conversation_started(conversation_started(platform))
    assert platform.prompts == []
    assert [p.payload.entry for p in platform.posts] == ["welcome"]


async def test_each_new_conversation_is_welcomed(
    platform: MemoryPlatform, fake_loom: FakeLoom, make_runner: Callable[..., Runner]
) -> None:
    runner = make_runner()
    await runner.home.conversation_started(conversation_started(platform, thread="t1"))
    await runner.home.conversation_started(conversation_started(platform, thread="t2"))
    assert [p.target for p in platform.posts] == [Target("dm-1", "t1"), Target("dm-1", "t2")]


async def test_prompts_the_platform_refuses_leave_the_welcome(
    platform: MemoryPlatform, fake_loom: FakeLoom, make_runner: Callable[..., Runner]
) -> None:
    platform.fail["set_prompts"] = [PlatformError("invalid_arguments", retryable=False)]
    runner = make_runner(ui={"suggested_prompts": PROMPTS[:1]})
    await runner.home.conversation_started(conversation_started(platform))
    assert [p.payload.entry for p in platform.posts] == ["welcome"]


async def test_intake_acks_a_new_conversation_and_stores_no_turn(
    store: Store, platform: MemoryPlatform, fake_loom: FakeLoom, make_runner: Callable[..., Runner]
) -> None:
    runner = make_runner()
    event = conversation_started(platform)
    await intake.take(event, store, platform, lambda: None, on_home=runner.home.on_event)
    assert platform.acks == [event]
    await eventually(lambda: len(platform.posts) == 1)
    assert await store.pick_stored(runner.holder, 30) is None

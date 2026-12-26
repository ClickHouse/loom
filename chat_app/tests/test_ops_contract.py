"""The commands, the Home and the welcome call Loom only through stable ops that read:
none asks a model, and none writes."""

from __future__ import annotations

from collections.abc import Callable

import pytest
from conftest import T0
from core.catalogs import answer, card, conversation_started, home_opened, waiting
from core.turns import both_passes, put
from fake_loom import FakeLoom
from loom.ops import spec
from loom_chat_app import commands
from loom_chat_app.adapters.testing import MemoryPlatform
from loom_chat_app.config import CommandWords
from loom_chat_app.lifecycle import Runner
from loom_chat_app.store.base import Store


@pytest.mark.parametrize("backend", ["embedded"], indirect=True)
async def test_every_op_the_commands_home_and_welcome_call_is_stable_and_reads(
    store: Store, platform: MemoryPlatform, fake_loom: FakeLoom, make_runner: Callable[..., Runner]
) -> None:
    fake_loom.catalogs["member-1@example.com"] = answer(
        card("Team chat", pending=[waiting("C1", "design", T0)])
    )
    platform.members_of["C1"] = ["member-1"]
    runner = make_runner(ui={"suggested_prompts": [{"title": "Deploys", "message": "When?"}]})
    for n, word in enumerate(commands.COMMANDS):
        await put(store, platform, f"m{n}", text=word, conversation=f"dm-{n}")
        await both_passes(store, runner)
    await runner.home.home_opened(home_opened(platform))
    await runner.home.conversation_started(conversation_started(platform))
    assert [p.payload.entry for p in platform.posts] == [
        "command_help",
        "command_sources",
        "command_status",
        "welcome",
    ]
    assert [view.entry for _, view in platform.homes] == ["home"]
    assert fake_loom.ops == ["knowledge.catalog"]
    assert "assistant.ask" not in fake_loom.ops and fake_loom.requests == []
    for op in set(fake_loom.ops):
        assert (spec(op).maturity, spec(op).read_only) == ("stable", True), op


def test_the_commands_are_the_three_reads_and_match_only_a_whole_message() -> None:
    assert commands.COMMANDS == ("help", "sources", "status")
    words = CommandWords(help="help", sources="", status="Status")
    said = ("help", "STATUS", "", "  ", "sources", "help me")
    assert [commands.match(text, words) for text in said] == [
        "help",
        "status",
        None,
        None,
        None,
        None,
    ]

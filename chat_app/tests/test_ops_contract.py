"""The commands, the Home and the welcome call Loom only through ops that read, stable
ones but for those `EXPERIMENTAL_ALLOWED` names: none asks a model, and none writes but
the sources command under consented delegation, which asks Loom for a fresh consent link
for a person with no grant. A direct message under consented delegation calls the same
ops besides its answer, and either writes only through the ops `WRITES_ALLOWED` names."""

from __future__ import annotations

from collections.abc import Callable

import pytest
from conftest import T0
from core.catalogs import answer, card, conversation_started, home_opened, waiting
from core.turns import both_passes, consented, put
from fake_loom import FakeLoom
from loom.ops import spec
from loom_chat_app import commands
from loom_chat_app.adapters.testing import MemoryPlatform, member
from loom_chat_app.config import CommandWords
from loom_chat_app.lifecycle import Runner
from loom_chat_app.store.base import Store

# The experimental ops the app may call, each read-only, and why. Each goes once Loom marks
# it stable.
EXPERIMENTAL_ALLOWED = {
    # The sources command and the connect lines list the observed sources a person may
    # present to; experimental until Loom marks it stable.
    "knowledge.source.list": "the observed sources a person may present to",
}


def allowed(op: str) -> bool:
    """Whether the app may call `op`: stable, or named in `EXPERIMENTAL_ALLOWED`."""
    return spec(op).maturity == "stable" or op in EXPERIMENTAL_ALLOWED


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
        "sources_observed_heading",
        "command_status",
        "welcome",
    ]
    assert [view.entry for _, view in platform.homes] == ["home"]
    assert fake_loom.ops == ["knowledge.catalog", "knowledge.source.list"]
    assert "assistant.ask" not in fake_loom.ops and fake_loom.requests == []
    for op in set(fake_loom.ops):
        assert allowed(op) and spec(op).read_only, op
    for op in EXPERIMENTAL_ALLOWED:
        assert (spec(op).maturity, spec(op).read_only) == ("experimental", True), op


# The ops a direct-message turn under consented delegation may call that write, and why.
WRITES_ALLOWED = {
    # The SDK's `token_for` asks Loom to sign a consent link for a person with no grant,
    # and Loom records each link it signs.
    "delegation.consent_link": "token_for signs a consent link",
}


@pytest.mark.parametrize("backend", ["embedded"], indirect=True)
async def test_a_delegated_direct_message_calls_stable_ops_and_writes_only_where_allowed(
    store: Store,
    platform: MemoryPlatform,
    fake_loom: FakeLoom,
    make_delegating: Callable[..., Runner],
) -> None:
    platform.people["member-1"] = member("member-1")
    # One answer acting for an asker with no consent, who gets the link; one under the
    # token their consent gives.
    await put(store, platform, "m1", thread_key="m1")
    await both_passes(store, make_delegating())
    await consented(store, platform, fake_loom)
    await put(store, platform, "m2", thread_key="m2")
    await both_passes(store, make_delegating())
    assert [p.payload.entry for p in platform.posts] == ["answer", "consent_line", "answer"]
    # The answer under the asker's token lists the observed sources they could connect.
    assert fake_loom.ops == [
        "delegation.consent_link",
        "assistant.ask",
        "assistant.ask",
        "knowledge.source.list",
    ]
    for op in set(fake_loom.ops) - {"assistant.ask"}:
        assert allowed(op), op
        assert spec(op).read_only or op in WRITES_ALLOWED, op


@pytest.mark.parametrize("backend", ["embedded"], indirect=True)
async def test_under_consented_delegation_the_commands_write_only_the_consent_link(
    store: Store,
    platform: MemoryPlatform,
    fake_loom: FakeLoom,
    make_delegating: Callable[..., Runner],
) -> None:
    platform.people["member-1"] = member("member-1")
    runner = make_delegating()
    # An asker with no consent, for whom the sources command asks for a fresh link.
    for n, word in enumerate(commands.COMMANDS):
        await put(store, platform, f"m{n}", text=word, conversation=f"dm-{n}")
        await both_passes(store, runner)
    assert [p.payload.entry for p in platform.posts] == [
        "command_help",
        "command_sources_none",
        "sources_observed_heading",
        "command_status",
    ]
    assert fake_loom.ops == [
        "knowledge.catalog",
        "delegation.consent_link",
        "knowledge.source.list",
    ]
    for op in set(fake_loom.ops):
        assert allowed(op), op
    assert {op for op in fake_loom.ops if not spec(op).read_only} == {"delegation.consent_link"}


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

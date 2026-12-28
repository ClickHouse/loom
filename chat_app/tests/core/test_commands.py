"""A direct message that is one command word alone gets the app's own reply, with no
model call; anything else, and the same word in a channel, is a question, and a direct
conversation of several people refuses the word as it refuses a question."""

from __future__ import annotations

from collections.abc import Callable
from datetime import timedelta
from pathlib import Path

import pytest
from conftest import T0
from fake_loom import FakeLoom
from loom_chat_app.adapters.base import Target
from loom_chat_app.adapters.testing import MemoryPlatform
from loom_chat_app.lifecycle import Runner
from loom_chat_app.store.base import Store

from core.catalogs import answer, card, lines, replies
from core.turns import both_passes, in_channel, put, turn

pytestmark = pytest.mark.parametrize("backend", ["embedded"], indirect=True)

WELCOME = "Ask me about your organisation's sources. I answer with dated citations."


async def test_help_replies_with_the_welcome_the_words_and_the_help_pointer(
    store: Store, platform: MemoryPlatform, fake_loom: FakeLoom, make_runner: Callable[..., Runner]
) -> None:
    tid = await put(store, platform, text="help")
    await both_passes(store, make_runner(ui={"help_pointer": "#help"}))
    done = await turn(store, tid)
    assert (done.state, done.outcome, done.reason, done.run_id) == (
        "posted",
        "command",
        "help",
        "",
    )
    [post] = platform.posts
    assert post.payload.entry == "command_help"
    assert lines(post.text) == f"{WELCOME}\nCommands: help, sources, status. For help: #help."
    # The reply is the turn's answer, in the question's thread, marked as the app's.
    assert post.target == Target("dm-1", "m1")
    assert post.metadata == {"type": "loom_answer", "run_id": "", "turn_id": tid, "part": "answer"}
    assert fake_loom.ops == []


async def test_help_reads_the_operator_s_welcome_file(
    store: Store,
    platform: MemoryPlatform,
    fake_loom: FakeLoom,
    make_runner: Callable[..., Runner],
    tmp_path: Path,
) -> None:
    home = tmp_path / "home.md"
    home.write_text("Ask **me** anything. See [the guide](https://example.com/guide).\n")
    await put(store, platform, text="help")
    await both_passes(store, make_runner(ui={"home_markdown_file": str(home)}))
    [post] = platform.posts
    assert post.text.startswith("Ask me anything. See the guide")
    assert fake_loom.ops == []


async def test_sources_reads_the_catalogue_once_acting_for_the_asker(
    store: Store, platform: MemoryPlatform, fake_loom: FakeLoom, make_runner: Callable[..., Runner]
) -> None:
    fake_loom.catalogs["member-1@example.com"] = answer(
        card("Team wiki", description="Runbooks and decisions. Kept by the platform team."),
        card("Tickets"),
    )
    tid = await put(store, platform, text="sources")
    await both_passes(store, make_runner(loom={"namespaces": ["policies"]}))
    done = await turn(store, tid)
    assert (done.state, done.outcome, done.reason) == ("posted", "command", "sources")
    assert replies(platform) == [
        "Sources you can search:\n• Team wiki — Runbooks and decisions.\n• Tickets"
    ]
    [(body, headers)] = fake_loom.catalog_asked
    assert (
        body.items()
        >= {
            "org": "acme",
            "namespace": "handbook",
            "namespaces": ["policies"],
            "include_items": False,
            "fields": ["pending_notice"],
        }.items()
    )
    assert (headers["X-Loom-On-Behalf-Of"], headers["X-Request-Id"]) == (
        "member-1@example.com",
        done.request_id,
    )
    assert fake_loom.ops == ["knowledge.catalog"]


async def test_sources_names_each_namespace_when_the_cards_span_several(
    store: Store, platform: MemoryPlatform, fake_loom: FakeLoom, make_runner: Callable[..., Runner]
) -> None:
    fake_loom.catalogs["member-1@example.com"] = answer(
        card("Team wiki"), card("Policies", namespace="policies")
    )
    await put(store, platform, text="sources")
    await both_passes(store, make_runner(loom={"namespaces": ["policies"]}))
    assert replies(platform) == [
        "Sources you can search:\n• Team wiki (handbook)\n• Policies (policies)"
    ]


async def test_sources_reads_an_answer_set_past_one_read_s_bound_in_parts(
    store: Store, platform: MemoryPlatform, fake_loom: FakeLoom, make_runner: Callable[..., Runner]
) -> None:
    extra = [f"team-{n:02}" for n in range(45)]
    fake_loom.catalogs["member-1@example.com"] = answer(
        card("Team wiki"),
        card("Runbooks", namespace="team-00"),
        card("Designs", namespace="team-44"),
    )
    await put(store, platform, text="sources")
    await both_passes(store, make_runner(loom={"namespaces": extra}))
    # Each read names the home namespace, which Loom checks the caller reads.
    assert [(b["namespace"], b["namespaces"]) for b, _ in fake_loom.catalog_asked] == [
        ("handbook", extra[:20]),
        ("handbook", extra[20:40]),
        ("handbook", extra[40:]),
    ]
    assert replies(platform) == [
        "Sources you can search:\n• Team wiki (handbook)\n• Runbooks (team-00)\n• Designs (team-44)"
    ]


@pytest.mark.parametrize(
    ("dashboard", "more"),
    [("https://loom.example.com", "And 2 more: https://loom.example.com"), ("", "And 2 more.")],
)
async def test_sources_shows_twenty_cards_and_how_many_more(
    store: Store,
    platform: MemoryPlatform,
    fake_loom: FakeLoom,
    make_runner: Callable[..., Runner],
    dashboard: str,
    more: str,
) -> None:
    cards = [card(f"Source {n:02}") for n in range(22)]
    fake_loom.catalogs["member-1@example.com"] = {**answer(*cards), "next": {"cursor": "c"}}
    await put(store, platform, text="sources")
    ui = {"dashboard_url": dashboard} if dashboard else {}
    await both_passes(store, make_runner(ui=ui))
    [reply] = replies(platform)
    shown = reply.split("\n")
    assert shown[1:21] == [f"• Source {n:02}" for n in range(20)]
    assert shown[21:] == [more]
    # The cursor is never followed.
    assert len(fake_loom.catalog_asked) == 1


async def test_a_failed_read_names_the_request_and_is_not_kept(
    store: Store, platform: MemoryPlatform, fake_loom: FakeLoom, make_runner: Callable[..., Runner]
) -> None:
    runner = make_runner(ui={"help_pointer": "#help"})
    fake_loom.catalog_error = (404, {"code": "UNKNOWN_OP", "message": "no"})
    tid = await put(store, platform, "m1", text="sources")
    await both_passes(store, runner)
    failed = await turn(store, tid)
    fake_loom.catalog_error = None
    await put(store, platform, "m2", text="sources")
    await both_passes(store, runner)
    assert replies(platform) == [
        "I couldn't list your sources right now; try again in a minute.\n"
        f"Request {failed.request_id}",
        "You have no sources to search here yet. For help: #help.",
    ]
    assert (failed.state, failed.outcome, failed.reason) == ("posted", "command", "sources")
    assert len(fake_loom.catalog_asked) == 2


async def test_a_person_refused_the_home_namespace_has_no_source_and_the_view_is_kept(
    store: Store, platform: MemoryPlatform, fake_loom: FakeLoom, make_runner: Callable[..., Runner]
) -> None:
    runner = make_runner(ui={"help_pointer": "#help"})
    fake_loom.catalog_error = (403, {"code": "AUTH_INSUFFICIENT", "message": "no"})
    for key in ("m1", "m2"):
        await put(store, platform, key, text="sources")
        await both_passes(store, runner)
    assert replies(platform) == ["You have no sources to search here yet. For help: #help."] * 2
    # Asking again cannot change a refusal of the person's reach.
    assert len(fake_loom.catalog_asked) == 1


@pytest.mark.parametrize("word", ["sources", "status"])
async def test_a_person_loom_refuses_to_act_for_reads_why_as_for_a_question(
    store: Store,
    platform: MemoryPlatform,
    fake_loom: FakeLoom,
    make_runner: Callable[..., Runner],
    word: str,
) -> None:
    runner = make_runner(ui={"help_pointer": "#help"})
    refused = {"code": "AUTH_INSUFFICIENT", "message": "no", "reason": "subject_refused"}
    fake_loom.catalog_error = (403, refused)
    first = await put(store, platform, "m1", text=word)
    await both_passes(store, runner)
    fake_loom.catalog_error = None
    second = await put(store, platform, "m2", text=word)
    await both_passes(store, runner)
    done = await turn(store, first)
    assert (done.state, done.outcome, done.reason) == ("failed", "refused", "subject_refused")
    assert platform.posts[0].payload.entry == "revoked"
    assert replies(platform)[0] == "Your account can't use this app. For help: #help."
    # The refusal is not kept: once Loom acts for the person again, the next read shows it.
    assert ((await turn(store, second)).outcome, len(fake_loom.catalog_asked)) == ("command", 2)


async def test_status_asks_no_model(
    store: Store, platform: MemoryPlatform, fake_loom: FakeLoom, make_runner: Callable[..., Runner]
) -> None:
    tid = await put(store, platform, text="  STATUS ")
    await both_passes(store, make_runner())
    done = await turn(store, tid)
    assert (done.outcome, done.reason) == ("command", "status")
    assert "assistant.ask" not in fake_loom.ops
    assert fake_loom.requests == []


@pytest.mark.parametrize("text", ["HELP", " help\n", "Help"])
async def test_the_word_matches_whatever_its_case_and_the_space_around_it(
    store: Store,
    platform: MemoryPlatform,
    fake_loom: FakeLoom,
    make_runner: Callable[..., Runner],
    text: str,
) -> None:
    tid = await put(store, platform, text=text)
    await both_passes(store, make_runner())
    assert ((await turn(store, tid)).outcome, fake_loom.requests) == ("command", [])


@pytest.mark.parametrize("text", ["help me", "help?", "sources please"])
async def test_more_than_the_word_is_a_question(
    store: Store,
    platform: MemoryPlatform,
    fake_loom: FakeLoom,
    make_runner: Callable[..., Runner],
    text: str,
) -> None:
    tid = await put(store, platform, text=text)
    await both_passes(store, make_runner())
    assert ((await turn(store, tid)).outcome, fake_loom.questions) == ("ok", [text])


async def test_a_word_set_empty_is_off_and_a_renamed_one_runs(
    store: Store, platform: MemoryPlatform, fake_loom: FakeLoom, make_runner: Callable[..., Runner]
) -> None:
    runner = make_runner(ui={"commands": {"help": "", "status": "health"}})
    first = await put(store, platform, "m1", text="help")
    await both_passes(store, runner)
    second = await put(store, platform, "m2", text="health")
    await both_passes(store, runner)
    assert ((await turn(store, first)).outcome, (await turn(store, second)).reason) == (
        "ok",
        "status",
    )
    assert fake_loom.questions == ["help"]


async def test_the_word_in_a_channel_mention_is_a_question(
    store: Store, platform: MemoryPlatform, fake_loom: FakeLoom, make_runner: Callable[..., Runner]
) -> None:
    in_channel(platform, "public")
    tid = await put(
        store, platform, conversation="channel-1", thread_key="m1", kind="mention", text="help"
    )
    await both_passes(store, make_runner())
    assert ((await turn(store, tid)).outcome, fake_loom.questions) == ("ok", ["help"])


async def test_the_word_in_a_direct_conversation_of_several_people_is_refused(
    store: Store, platform: MemoryPlatform, fake_loom: FakeLoom, make_runner: Callable[..., Runner]
) -> None:
    # The platform delivers only a mention there, and the app answers in none.
    in_channel(platform, "group_direct", "member-2")
    tid = await put(
        store, platform, conversation="channel-1", thread_key="m1", kind="mention", text="help"
    )
    await both_passes(store, make_runner())
    done = await turn(store, tid)
    assert (done.state, done.outcome, done.reason) == ("failed", "refused", "group_dm")
    assert [p.payload.entry for p in platform.posts] == ["group_dm"]
    assert fake_loom.ops == [] and fake_loom.questions == []


async def test_a_command_behind_the_asker_s_open_question_waits_its_turn(
    store: Store, platform: MemoryPlatform, fake_loom: FakeLoom, make_runner: Callable[..., Runner]
) -> None:
    runner = make_runner()
    asked = await put(store, platform, "m1", posted_at=T0)
    command = await put(store, platform, "m2", text="help", posted_at=T0 + timedelta(seconds=10))
    for _ in range(2):  # both admission passes, before either answering pass
        picked = await store.pick_stored(runner.holder, 30)
        assert picked is not None
        await runner.run_turn(picked)
    assert [p.payload.entry for p in platform.posts if p.payload.entry != "progress"] == [
        "queued_note"
    ]
    while (picked := await store.pick(runner.holder, 30)) is not None:
        await runner.run_turn(picked)
    assert ((await turn(store, asked)).outcome, (await turn(store, command)).outcome) == (
        "ok",
        "command",
    )
    entries = [p.payload.entry for p in platform.posts]
    assert entries.index("answer") < entries.index("command_help")

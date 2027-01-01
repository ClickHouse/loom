"""An answer splits only where its structure allows: code between lines, each part a whole
code block; a table whole, or as code past the platform's table limits. Every message
stays within the platform's limits, an answer past four messages says what it left out
and keeps its tail, and a lost lease part-way leaves the rest to the lost-answer note."""

from __future__ import annotations

import re
from collections.abc import Callable, Sequence
from typing import Any

import pytest
from conftest import Backend
from core.turns import QUESTION, TTL, both_passes, in_channel, put, turn
from fake_loom import FakeLoom
from loom_chat_app import inventory
from loom_chat_app.adapters.base import PlatformError, Posted
from loom_chat_app.adapters.slack import blocks
from loom_chat_app.adapters.testing import LIMITS, MemoryPlatform, dm_conversation
from loom_chat_app.adapters.testing import render as render_plain
from loom_chat_app.lifecycle import Runner
from loom_chat_app.renderer import ir, markdown, split
from loom_chat_app.store.base import Store

embedded = pytest.mark.parametrize("backend", ["embedded"], indirect=True)

MARKER = "[doc:handbook/deploys.md § Deploys > Freeze]"
SENTENCE = "Deploys freeze on Fridays and resume on Mondays after the review. "
DASHBOARD = "https://loom.example.com"
DOCS = "https://docs.example.com/handbook/deploys/freeze-window"


def omission(chars: int) -> ir.Block:
    return ir.Paragraph((ir.Text(f"left out {chars}"),))


def slack_parts(
    text: str, tail: tuple[ir.Block, ...] = (), cited: Sequence[str] = ()
) -> list[ir.Payload]:
    parts = split.parts(markdown.parse(text, cited), tail, blocks.LIMITS, omission=omission)
    return [blocks.render(ir.Document("answer", "thread", p, {})) for p in parts.messages]


def within(payload: ir.Payload, limits: split.Limits = blocks.LIMITS) -> None:
    """The platform's limits hold for one message."""
    shown = payload.body["blocks"]
    assert len(shown) <= limits.blocks_per_message
    texts = [
        b["text"]["text"] if b["type"] == "section" else b["elements"][0]["text"]
        for b in shown
        if b["type"] in ("section", "context")
    ]
    assert all(len(t) <= limits.chars_per_block for t in texts)
    assert sum(len(t) for t in texts) <= limits.chars_per_message
    tables = [b for b in shown if b["type"] == "table"]
    assert len(tables) <= limits.tables_per_message
    cells = [c["text"] for b in tables for r in b["rows"] for c in r]
    assert sum(len(c) for c in cells) <= limits.table_chars_per_message
    assert len(payload.text) <= blocks.FALLBACK_MAX and payload.omitted == 0


def test_a_long_code_block_splits_between_lines_into_whole_code_blocks() -> None:
    code = "\n".join(f"step_{i} = run('<deploy>', retries=3)  # & log" for i in range(700))
    assert len(code) > 30_000
    payloads = slack_parts(f"Run this:\n\n```python\n{code}\n```\n\nThen check.")
    for p in payloads:
        within(p)
    sections = [b["text"]["text"] for p in payloads for b in p.body["blocks"]]
    fenced = [t for t in sections if t.startswith("```")]
    assert len(fenced) > 10 and all(t.startswith("```\n") and t.endswith("\n```") for t in fenced)
    lines = [blocks_text[4:-4] for blocks_text in fenced]
    unescaped = "\n".join(lines).replace("&lt;", "<").replace("&gt;", ">").replace("&amp;", "&")
    assert unescaped == code
    assert sections[0] == "Run this:" and sections[-1] == "Then check."


def test_tables_show_as_table_blocks_one_a_message_and_one_past_the_row_limit_as_code() -> None:
    small = "| a | b |\n|---|---|\n| 1 | 2 |\n"
    large = "| n | v |\n|---|---|\n" + "".join(f"| {i} | x |\n" for i in range(25))
    first, second = slack_parts(f"{small}\n{large}\n{small}")
    kinds = [[b["type"] for b in p.body["blocks"]] for p in (first, second)]
    assert kinds == [["table", "section"], ["table"]]
    assert first.body["blocks"][1]["text"]["text"].startswith("```\nn  | v\n")
    assert first.body["blocks"][0]["rows"][0] == [
        {"type": "raw_text", "text": "a"},
        {"type": "raw_text", "text": "b"},
    ]
    # A platform that shows no table shows each as code.
    parts = split.parts(markdown.parse(small, []), [], LIMITS, omission=omission)
    assert [type(b) for p in parts.messages for b in p] == [ir.CodeBlock]


def test_a_fenced_block_across_a_natural_boundary_is_split_outside_it() -> None:
    prose = SENTENCE * 40  # about 2,600 characters
    code = "\n".join(f"line {i}" for i in range(250))  # about 2,000
    payloads = slack_parts(f"{prose}\n\n{prose}\n\n```\n{code}\n```\n\n{prose}\n\n{prose}" * 2)
    for p in payloads:
        within(p)
    fenced = [b["text"]["text"] for p in payloads for b in p.body["blocks"] if "```" in str(b)]
    assert fenced == [f"```\n{code}\n```"] * 2


def test_a_paragraph_deep_in_quotes_is_fitted_once_and_keeps_every_word() -> None:
    payloads = slack_parts("> " * 15 + "freeze " * 2000)
    for p in payloads:
        within(p)
    assert sum(p.text.count("freeze") for p in payloads) == 2000


def test_a_paragraph_cut_past_four_messages_counts_no_blank_line_between_its_pieces() -> None:
    [paragraph] = markdown.parse(SENTENCE * 950, ())
    told: list[int] = []

    def line(chars: int) -> ir.Block:
        told.append(chars)
        return omission(chars)

    cut = split.parts([paragraph], (), blocks.LIMITS, omission=line)
    pieces = split.expand(paragraph, blocks.LIMITS)
    shown = sum(len(m) for m in cut.messages) - 1  # every block but the omission line
    left = sum(len(ir.plain_blocks((p,))) for p in pieces[shown:])
    assert cut.cut and len(pieces) - shown > 1 and told[-1] == left


@pytest.mark.parametrize("label", ["", DOCS, "the freeze window"])
def test_a_link_measures_at_least_its_markup(label: str) -> None:
    paragraph = ir.Paragraph((ir.Link(label, DOCS),))
    assert split.size(paragraph) >= len(blocks.mrkdwn(paragraph.inlines))


def test_a_list_of_cited_bare_urls_is_split_as_its_links_render() -> None:
    # Each bare URL is its URL alone in the plain text, and `<url|url>` in markup.
    urls = [f"{DOCS}/{i:03d}" for i in range(48)]
    text = "\n".join(f"- {u}" for u in urls)
    plain = ir.plain_blocks(markdown.parse(text, urls))
    assert blocks.TEXT_MAX - 100 < len(plain) < blocks.TEXT_MAX
    payloads = slack_parts(text, cited=urls)
    for p in payloads:
        within(p)
    shown = "".join(b["text"]["text"] for p in payloads for b in p.body["blocks"])
    assert all(f"<{u}|{u}>" in shown for u in urls)


async def test_the_plain_text_holds_every_word_of_the_answer() -> None:
    words = [f"w{i}" for i in range(40)]
    text = (
        f"# {words[0]} {words[1]}\n\n{words[2]} **{words[3]}** _{words[4]}_ ~~{words[5]}~~ "
        f"`{words[6]}` [{words[7]}](https://elsewhere.example.net/{words[8]})\n\n"
        f"- {words[9]}\n  - {words[10]}\n- {words[11]}\n\n1. {words[12]}\n2. {words[13]}\n\n"
        f"> {words[14]}\n> {words[15]}\n\n```\n{words[16]}\n```\n\n"
        f"| {words[17]} | {words[18]} |\n|---|---|\n| {words[19]} | {words[20]} |\n\n---\n\n"
        + " ".join(words[21:])
    )
    doc = ir.Document("answer", "thread", tuple(markdown.parse(text, [])), {})
    for shown in (blocks.render(doc).text, render_plain(doc).text, ir.plain(doc)):
        assert all(re.search(rf"\b{w}\b", shown) for w in words), shown


def answers(platform: MemoryPlatform) -> list[Any]:
    return [p for p in platform.posts if p.payload.entry == "answer"]


async def asked(store: Store, platform: MemoryPlatform, delivery: str) -> str:
    """A question answered in its thread, or under `asker` delivery one in a private
    channel answered in the asker's direct conversation; the turn id."""
    if delivery == "asker":
        in_channel(platform, "private", "member-2")
        return await put(store, platform, conversation="channel-1", thread_key="m1", kind="mention")
    return await put(store, platform)


def pointed(platform: MemoryPlatform) -> list[str]:
    """Whom each pointer at the direct conversation was shown to."""
    return [p.private_to for p in platform.posts if p.payload.entry == "delivered_pointer"]


@embedded
async def test_an_answer_past_four_messages_states_what_it_left_out_and_keeps_its_tail(
    store: Store, platform: MemoryPlatform, fake_loom: FakeLoom, make_runner: Callable[..., Runner]
) -> None:
    fake_loom.answers[QUESTION] = f"Freezes start Friday {MARKER}.\n\n" + SENTENCE * 950
    assert len(fake_loom.answers[QUESTION]) > 60_000
    tid = await put(store, platform)
    await both_passes(store, make_runner(ui={"dashboard_url": DASHBOARD}))
    done = await turn(store, tid)
    assert (done.state, done.outcome) == ("posted", "ok")
    posts = answers(platform)
    assert [p.metadata["seq"] for p in posts] == ["1/4", "2/4", "3/4", "4/4"]
    for p in posts:
        assert isinstance(p.payload, ir.Rendered) and p.payload.entry == "answer"
        assert p.payload.vars["part"] == p.metadata["seq"] and p.metadata["part"] == "answer"
        assert len(p.text) <= LIMITS.chars_per_message + 1000
    *_, last = posts
    left_out = re.search(r"the last ([\d,]+) characters were left out\.", last.text)
    assert left_out is not None and int(left_out.group(1).replace(",", "")) > 10_000
    run = f"{DASHBOARD}/runs?namespace=handbook&run=run-1"
    assert f"Its sources and steps ({run})" in last.text
    # The sources follow the omission line, on the last part only.
    lines = last.text.split("\n")
    assert lines[-2] == "Sources" and lines[-1].startswith("[1] Deploy handbook (Mar 2026)")
    assert all("Sources" not in p.text.split("\n") for p in posts[:-1])
    assert [r["seq"] for r in done.marks["posted"] if r["part"] == "answer"] == [
        "1/4",
        "2/4",
        "3/4",
        "4/4",
    ]


@embedded
@pytest.mark.parametrize("delivery", ["thread", "asker"])
async def test_a_lease_lost_after_the_first_part_leaves_the_rest_to_the_lost_answer_note(
    store: Store,
    backend: Backend,
    platform: MemoryPlatform,
    fake_loom: FakeLoom,
    make_runner: Callable[..., Runner],
    monkeypatch: pytest.MonkeyPatch,
    delivery: str,
) -> None:
    fake_loom.answers[QUESTION] = SENTENCE * 450  # three messages
    tid = await asked(store, platform, delivery)
    lost = False
    post, fence = platform.post, store.fence

    async def posting(*args: Any, **kwargs: Any) -> Posted:
        nonlocal lost
        posted = await post(*args, **kwargs)
        lost = lost or kwargs["metadata"].get("part") == "answer"
        return posted

    async def fencing(*args: Any) -> bool:
        return False if lost else await fence(*args)

    monkeypatch.setattr(platform, "post", posting)
    monkeypatch.setattr(store, "fence", fencing)
    await both_passes(store, make_runner())
    assert [p.metadata["seq"] for p in answers(platform)] == ["1/3"]
    # The replica that takes the turn next finds the first part alone.
    monkeypatch.setattr(store, "fence", fence)
    await backend.lapse_leases()
    assert await store.reap(max_attempts=5) == [(tid, "stored")]
    again = await store.pick_stored("replica-b", TTL)
    assert again is not None
    await make_runner("replica-b").run_turn(again)
    done = await turn(store, tid)
    assert (done.state, done.outcome, done.reason) == ("failed", "error", "lost_answer")
    assert len(fake_loom.requests) == 1
    [note] = [p for p in platform.posts if p.payload.entry == "lost_answer"]
    [answer] = answers(platform)
    assert note.target == answer.target
    if delivery == "asker":
        assert answer.target.conversation == dm_conversation("member-1")
        assert note.payload.place == "dm"
        in_conversation = [p for p in platform.posts if p.target.conversation == "channel-1"]
        assert [p.payload.entry for p in in_conversation if not p.private_to] == []
        # The asker alone is pointed at the note, as at an answer.
        assert pointed(platform) == ["member-1"]


@embedded
@pytest.mark.parametrize("delivery", ["thread", "asker"])
@pytest.mark.parametrize("note_refused", [False, True])
async def test_a_part_the_platform_refuses_leaves_the_rest_to_the_lost_answer_note(
    store: Store,
    platform: MemoryPlatform,
    fake_loom: FakeLoom,
    make_runner: Callable[..., Runner],
    monkeypatch: pytest.MonkeyPatch,
    note_refused: bool,
    delivery: str,
) -> None:
    fake_loom.answers[QUESTION] = SENTENCE * 450  # three messages
    tid = await asked(store, platform, delivery)
    post = platform.post

    async def posting(*args: Any, **kwargs: Any) -> Posted:
        meta = kwargs["metadata"]
        if meta.get("seq") == "2/3" or (note_refused and meta.get("part") == "note"):
            raise PlatformError("invalid_blocks", retryable=False)
        return await post(*args, **kwargs)

    monkeypatch.setattr(platform, "post", posting)
    await both_passes(store, make_runner())
    done = await turn(store, tid)
    [answer] = answers(platform)
    assert answer.metadata["seq"] == "1/3"
    notes = [p for p in platform.posts if p.payload.entry == "lost_answer"]
    if note_refused:
        # The platform takes nothing more: the turn settles with its refusal.
        assert (done.state, done.reason, notes) == ("failed", "invalid_blocks", [])
    else:
        assert (done.state, done.outcome, done.reason) == ("failed", "error", "lost_answer")
        assert [n.target for n in notes] == [answer.target]
    assert pointed(platform) == (["member-1"] if delivery == "asker" and not note_refused else [])


@embedded
async def test_a_resumed_turn_that_finds_every_part_settles_as_posted(
    store: Store,
    backend: Backend,
    platform: MemoryPlatform,
    fake_loom: FakeLoom,
    make_runner: Callable[..., Runner],
) -> None:
    tid = await put(store, platform)
    assert await store.pick_stored("replica-gone", TTL) is not None
    parts = [(ir.Paragraph((ir.Text(f"Part {k}."),)),) for k in (1, 2, 3)]
    gone = make_runner("replica-gone")
    sent = await gone.post_parts(
        await turn(store, tid),
        gone.answer_target(await turn(store, tid)),
        "answer",
        parts,
        {},
        run_id="run-0",
    )
    assert len(sent) == 3
    await backend.lapse_leases()
    assert await store.reap(max_attempts=5) == [(tid, "stored")]
    again = await store.pick_stored("replica-a", TTL)
    assert again is not None
    await make_runner().run_turn(again)
    done = await turn(store, tid)
    assert (done.state, done.reason) == ("posted", "found_post")
    assert len(answers(platform)) == 3 and fake_loom.requests == []


@embedded
async def test_the_answer_previews_as_its_example_answer_posts(
    store: Store, platform: MemoryPlatform, fake_loom: FakeLoom, make_runner: Callable[..., Runner]
) -> None:
    example = inventory.load()["answer"].example
    fake_loom.answers[QUESTION] = example["answer"]
    for event in fake_loom.events:
        if isinstance(event, dict) and event.get("object") == "loom.citations":
            [cited] = event["citations"]
            event["citations"] = [
                cited
                | {"text": example["marker"], "ref": example["marker"]}
                | {k: example[k] for k in ("title", "link", "date")}
            ]
    await put(store, platform)
    await both_passes(store, make_runner())
    shown = inventory.preview(platform.name, "answer")
    posted = [dict(p.payload.body) for p in answers(platform)]
    # The buttons the answer ends with preview as their own entry, `answer_actions`.
    for key in ("buttons", "labels", "confirms"):
        posted[-1].pop(key, None)
    assert shown == {"parts": posted}
    assert "Release calendar" in str(shown)


def test_every_adapter_renders_a_payload_and_only_the_inventory_seals_it() -> None:
    from adapters.second import SecondPlatform

    doc = ir.Document(
        "answer", "thread", tuple(markdown.parse("**Fridays**, see [1].\n\n---", [])), {}
    )
    for render in (blocks.render, render_plain, SecondPlatform().render):
        assert isinstance(render(doc), ir.Payload)
    [rendered] = inventory.render_parts(MemoryPlatform(), "answer", [doc.nodes], {})
    assert isinstance(rendered, ir.Rendered) and rendered.vars == {"part": "1/1"}

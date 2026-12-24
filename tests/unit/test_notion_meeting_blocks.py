"""A page's meeting block (`notion_fake`): the client reads its summary, notes and
transcript through the pointers the block holds, the Markdown writes each under a heading
of its own, and the page's turn map is a meeting's: the summary one turn of the platform's
assistant, each labelled transcript paragraph a turn of its speaker, and the notes their
blocks' creators' turns."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

import httpx
import pytest

from server.clients import notion, upstream_draw
from server.knowledge.app.source_sync_notion import page_item
from server.knowledge.domain import convert
from server.knowledge.domain.kinds import notion as kind
from tests.unit.notion_fake import TOKEN, PageStore, oid, paragraph
from tests.unit.upstream_budget_fake import FakeBudgets

PAGE = oid(1)
MEETING, SUMMARY, NOTES, TRANSCRIPT = oid(1, "b"), oid(2, "b"), oid(3, "b"), oid(4, "b")
ANA = {"object": "user", "id": oid(1, "e")}
BO = {"object": "user", "id": oid(2, "e")}
STARTED = "2026-02-03T15:00:00.000Z"


def _by(block: dict[str, Any], who: dict[str, Any], block_id: str) -> dict[str, Any]:
    return {**block, "id": block_id, "created_by": who, "last_edited_by": who}


def _meeting(block_id: str = MEETING, *, title: str = "Weekly sync", **pointers: str) -> dict:
    rich = [{"type": "text", "plain_text": title}]
    return _by(
        {
            "object": "block",
            "type": "meeting_notes",
            "has_children": False,
            "meeting_notes": {
                "title": rich,
                "status": "notes_ready",
                "children": {f"{k}_block_id": v for k, v in pointers.items()},
                "calendar_event": {"start_time": STARTED, "end_time": STARTED},
            },
        },
        ANA,
        block_id,
    )


def _store(*, transcript: list[str] | None = None, **pointers: str) -> PageStore:
    """A page holding a paragraph and a meeting block whose sections the store holds."""
    store = PageStore()
    store.add_page(PAGE, title="Weekly sync notes", creator=ANA["id"])
    found = pointers or {"summary": SUMMARY, "notes": NOTES, "transcript": TRANSCRIPT}
    store.blocks[PAGE] = [_by(paragraph("Agenda below."), ANA, oid(9, "b")), _meeting(**found)]
    store.blocks[SUMMARY] = [paragraph("The team agreed to ship the importer.")]
    store.blocks[NOTES] = [
        _by(_item("Ana takes the importer."), ANA, oid(5, "b")),
        _by(_item("Bo reviews the cache change."), BO, oid(6, "b")),
    ]
    lines = transcript if transcript is not None else ["Ana: I can take it.", "Bo: I'll review."]
    store.blocks[TRANSCRIPT] = [paragraph(line) for line in lines]
    return store


def _item(text: str) -> dict[str, Any]:
    rich = paragraph(text)["paragraph"]["rich_text"]
    return {"type": "bulleted_list_item", "bulleted_list_item": {"rich_text": rich}}


async def _blocks(
    store: PageStore, monkeypatch: pytest.MonkeyPatch, *, max_requests: int = 10
) -> list[dict[str, Any]]:
    client = httpx.AsyncClient(transport=httpx.MockTransport(store.answer))
    monkeypatch.setattr(notion, "get_client", lambda: client)
    return await notion.page_blocks(TOKEN, PAGE, max_requests=max_requests)


def _document(store: PageStore, blocks: list[dict[str, Any]]) -> Any:
    markdown, spans, _ = convert.page_markdown_spans(blocks)
    return kind.page_document(
        page_item(store.pages[PAGE]), blocks, markdown, spans, uri="https://x"
    )


async def test_the_client_reads_each_section_by_its_pointer(
    monkeypatch: pytest.MonkeyPatch,
    draw_scope: upstream_draw.DrawScope,
    upstream_budgets: FakeBudgets,
) -> None:
    store = _store()
    blocks = await _blocks(store, monkeypatch)
    assert store.paths("GET") == [
        f"/blocks/{PAGE}/children",
        f"/blocks/{SUMMARY}/children",
        f"/blocks/{NOTES}/children",
        f"/blocks/{TRANSCRIPT}/children",
    ]
    sections = blocks[1]["meeting_sections"]
    assert list(sections) == ["summary", "notes", "transcript"]
    # The sections' reads count against the page's bound like any other block's.
    store.ledger.clear()
    with pytest.raises(notion.TooLarge):
        await _blocks(store, monkeypatch, max_requests=3)


async def test_the_markdown_heads_each_section_and_leaves_out_a_missing_one(
    monkeypatch: pytest.MonkeyPatch,
    draw_scope: upstream_draw.DrawScope,
    upstream_budgets: FakeBudgets,
) -> None:
    blocks = await _blocks(_store(), monkeypatch)
    text, skipped = convert.page_markdown(blocks)
    assert text == (
        "Agenda below.\n\n## Weekly sync\n\n"
        "### Summary\n\nThe team agreed to ship the importer.\n\n"
        "### Notes\n\n- Ana takes the importer.\n- Bo reviews the cache change.\n\n"
        "### Transcript\n\nAna: I can take it.\n\nBo: I'll review."
    )
    assert skipped == {}
    # No transcript pointer: two sections, and the transcript counted as left out. A
    # pointer the store answers 404 for: likewise.
    unfound = _store(summary=SUMMARY, notes=NOTES, transcript=oid(8, "b"))
    unfound.unshared.add(oid(8, "b"))
    for store in (_store(summary=SUMMARY, notes=NOTES), unfound):
        text, skipped = convert.page_markdown(await _blocks(store, monkeypatch))
        assert "### Summary" in text and "### Notes" in text
        assert "### Transcript" not in text and "Ana: I can take it." not in text
        assert skipped == {"meeting_notes.transcript": 1}
    # A section that holds no text is left out with its heading, and not counted.
    store = _store()
    store.blocks[SUMMARY] = []
    text, skipped = convert.page_markdown(await _blocks(store, monkeypatch))
    assert "### Summary" not in text and "### Notes" in text and skipped == {}


async def test_a_meeting_page_maps_its_summary_notes_and_speakers(
    monkeypatch: pytest.MonkeyPatch,
    draw_scope: upstream_draw.DrawScope,
    upstream_budgets: FakeBudgets,
) -> None:
    store = _store()
    doc = _document(store, await _blocks(store, monkeypatch))
    tm = doc.turn_map
    assert (tm.kind, tm.time_precision, tm.item_type) == ("meeting", "section", doc.item_type)
    assert doc.item_type == "meeting_transcript"
    assert tm.item_time == datetime(2026, 2, 3, 15, tzinfo=UTC)
    said = [(t.speaker, t.author_kind, doc.text[t.char_start : t.char_end]) for t in tm.turns]
    assert said == [
        # The paragraph and the meeting's heading: Ana's blocks, one run.
        ("", "person", "Agenda below.\n\n## Weekly sync"),
        ("Summary", "agent", "The team agreed to ship the importer."),
        ("", "person", "- Ana takes the importer."),
        ("", "person", "- Bo reviews the cache change."),
        ("Ana", "person", "Ana: I can take it."),
        ("Bo", "person", "Bo: I'll review."),
    ]
    # The notes' turns are their creators'; the transcript's name their speakers only.
    assert [t.speaker_ref for t in tm.turns] == [0, -1, 0, 1, -1, -1]
    assert [t.turn_id for t in tm.turns] == [1, 2, 3, 4, 5, 6]
    assert {"name:ana", "name:bo"} <= set(tm.speaker_keys())
    assert doc.counts == {}


async def test_an_unlabelled_transcript_gives_no_turns_and_is_counted(
    monkeypatch: pytest.MonkeyPatch,
    draw_scope: upstream_draw.DrawScope,
    upstream_budgets: FakeBudgets,
) -> None:
    store = _store(transcript=["we can take it", "and review it after"])
    doc = _document(store, await _blocks(store, monkeypatch))
    assert "we can take it" in doc.text
    assert not any(doc.text[t.char_start : t.char_end].startswith("we") for t in doc.turn_map.turns)
    assert doc.counts == {"transcript_unlabelled": 1}


async def test_two_meeting_blocks_give_the_turns_of_both_in_text_order(
    monkeypatch: pytest.MonkeyPatch,
    draw_scope: upstream_draw.DrawScope,
    upstream_budgets: FakeBudgets,
) -> None:
    store = _store()
    second = oid(7, "b")
    store.blocks[PAGE].append(_meeting(oid(10, "b"), title="Retro", transcript=second))
    store.blocks[second] = [paragraph("Cy: the release slipped a day.")]
    doc = _document(store, await _blocks(store, monkeypatch))
    assert doc.text.endswith("## Retro\n\n### Transcript\n\nCy: the release slipped a day.")
    starts = [t.char_start for t in doc.turn_map.turns]
    assert starts == sorted(starts)
    assert [t.speaker for t in doc.turn_map.turns if t.speaker][-3:] == ["Ana", "Bo", "Cy"]
    # The first meeting's start times the page.
    assert doc.turn_map.item_time == datetime(2026, 2, 3, 15, tzinfo=UTC)

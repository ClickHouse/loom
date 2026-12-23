"""A page's turn map (`kinds.notion.page_turn_map` through `page_document`): one turn per
run of blocks one user created, a block's turn its own text and never its children's at
any depth, so cutting one author's turns leaves every character of the others' blocks;
its participants by user id; the item type a meeting block gives; and spans that describe
the Markdown `page_markdown` writes, byte for byte."""

from __future__ import annotations

import re
from typing import Any

import pytest

from server.knowledge.app.source_sync_notion import page_item
from server.knowledge.domain import convert, kinds
from server.knowledge.domain.discussion import Participant
from server.knowledge.domain.kinds import notion as kind

A = {"object": "user", "id": "a0000001-aaaa-4aaa-8aaa-000000000001"}
B = {"object": "user", "id": "b0000002-bbbb-4bbb-8bbb-000000000002"}
C = {"object": "user", "id": "c0000003-cccc-4ccc-8ccc-000000000003"}
BOT = {"object": "user", "id": "d0000004-dddd-4ddd-8ddd-000000000004", "type": "bot"}


def _rt(text: str) -> list[dict[str, Any]]:
    return [{"type": "text", "plain_text": text, "annotations": {}, "href": None}]


class _Blocks:
    """Blocks with ids in the order they are made, each by its creator."""

    def __init__(self) -> None:
        self.n = 0

    def __call__(
        self,
        kind_: str,
        text: str,
        who: dict[str, Any] | None,
        *children: dict[str, Any],
        editor: dict[str, Any] | None = None,
        **body: Any,
    ) -> dict[str, Any]:
        self.n += 1
        block: dict[str, Any] = {
            "id": f"{self.n:08x}-0000-4000-8000-000000000000",
            "type": kind_,
            kind_: {"rich_text": _rt(text), **body},
        }
        if who is not None:
            block["created_by"] = who
            block["last_edited_by"] = editor or who
        if children:
            block["children"] = list(children)
        return block

    def table(self, who: dict[str, Any], *rows: tuple[dict[str, Any], list[str]]) -> dict:
        found = []
        for creator, cells in rows:
            self.n += 1
            found.append(
                {
                    "id": f"{self.n:08x}-0000-4000-8000-000000000000",
                    "type": "table_row",
                    "table_row": {"cells": [_rt(c) for c in cells]},
                    "created_by": creator,
                    "last_edited_by": creator,
                }
            )
        return {
            "id": "ffffffff-0000-4000-8000-000000000000",
            "type": "table",
            "table": {"table_width": 2},
            "created_by": who,
            "last_edited_by": who,
            "children": found,
        }


def _page(creator: dict[str, Any] = A, **properties: Any) -> dict[str, Any]:
    return {
        "object": "page",
        "id": "11111111-1111-4111-8111-111111111111",
        "url": "https://pages.example.com/Runbook-11111111",
        "created_time": "2026-01-01T00:00:00.000Z",
        "last_edited_time": "2026-01-02T00:00:00.000Z",
        "created_by": creator,
        "last_edited_by": C,
        "properties": {"Name": {"id": "title", "type": "title", "title": _rt("Runbook")}}
        | properties,
    }


def _document(blocks: list[dict[str, Any]], page: dict[str, Any] | None = None) -> Any:
    markdown, spans, skipped = convert.page_markdown_spans(blocks)
    return kind.page_document(
        page_item(page or _page()), blocks, markdown, spans, skipped, uri="https://x"
    )


def _cut(text: str, ranges: list[tuple[int, int]]) -> str:
    out, at = [], 0
    for start, end in sorted(ranges):
        out.append(text[at:start])
        at = end
    return "".join(out) + text[at:]


def _turns_of(doc: Any, who: dict[str, Any]) -> list[tuple[int, int]]:
    people = doc.turn_map.participants
    return [
        (t.char_start, t.char_end)
        for t in doc.turn_map.turns
        if t.speaker_ref >= 0 and people[t.speaker_ref].store_id == who["id"]
    ]


def test_a_run_of_one_creator_s_blocks_is_one_turn_after_the_lead_lines() -> None:
    b = _Blocks()
    blocks = [b("paragraph", "First.", A), b("paragraph", "Second.", A), b("paragraph", "B.", B)]
    summary = {"id": "s", "type": "rich_text", "rich_text": _rt("Restart order")}
    doc = _document(blocks, _page(Summary=summary))
    lead = "Summary: Restart order\n\n"
    assert doc.text == lead + "First.\n\nSecond.\n\nB."
    turns = [(t.turn_id, t.speaker_ref, t.char_start, t.char_end) for t in doc.turn_map.turns]
    at = len(lead)
    assert turns == [(1, 0, at, at + 15), (2, 1, at + 17, at + 19)]
    assert doc.text[at : at + 15] == "First.\n\nSecond."
    # Neither the title nor the lead lines are in any turn.
    assert all(t.char_start >= at for t in doc.turn_map.turns)


def test_each_block_s_turn_holds_its_own_text_at_every_depth() -> None:
    b = _Blocks()
    blocks = [
        b("bulleted_list_item", "A item", A, b("bulleted_list_item", "B nested item", B)),
        b("quote", "A quote", A, b("paragraph", "B inside the quote", B)),
        b("toggle", "A toggle", A, b("paragraph", "B under the toggle", B)),
        b.table(A, (A, ["A head", "A cell"]), (B, ["B row", "B cell"]), (A, ["A row", "A end"])),
        b("numbered_list_item", "A first", A, b("numbered_list_item", "B under first", B)),
        b("numbered_list_item", "A second", A),
    ]
    doc = _document(blocks)
    assert doc.text == (
        "- A item\n  - B nested item\n\n"
        "> A quote\n>\n> B inside the quote\n\n"
        "A toggle\n\nB under the toggle\n\n"
        "| A head | A cell |\n| --- | --- |\n| B row | B cell |\n| A row | A end |\n\n"
        "1. A first\n   1. B under first\n2. A second"
    )
    a_own = ["- A item", "> A quote", "A toggle", "| A head | A cell |", "| A row | A end |"]
    a_own += ["1. A first", "2. A second"]
    b_own = [
        "  - B nested item",
        "> B inside the quote",
        "B under the toggle",
        "| B row | B cell |",
    ]
    b_own += ["   1. B under first"]
    a_turns, b_turns = _turns_of(doc, A), _turns_of(doc, B)
    assert [doc.text[s:e] for s, e in b_turns] == b_own
    # Cutting one author's turns leaves every character of the other's blocks.
    without_b, without_a = _cut(doc.text, b_turns), _cut(doc.text, a_turns)
    assert all(own in without_b for own in a_own)
    assert not any(own.strip(" >-1.") in without_b for own in b_own)
    assert all(own in without_a for own in b_own)
    assert not any(own.strip(" >-12.|") in without_a for own in a_own)


def test_the_participants_are_every_creator_and_last_editor_once_by_user_id() -> None:
    b = _Blocks()
    blocks = [
        b("paragraph", "Written by A, last edited by B.", A, editor=B),
        b("paragraph", "Written and edited by B.", B),
        b("paragraph", "Written by A, edited by A.", A),
        b("paragraph", "No creator given.", None),
    ]
    doc = _document(blocks, _page(creator=C))
    # The page's creator first, then each block's creator and last editor as met. The
    # page's own last editor (C here too) is no participant for being one.
    assert doc.turn_map.participants == (
        Participant("", "", C["id"], store_kind="notion"),
        Participant("", "", A["id"], store_kind="notion"),
        Participant("", "", B["id"], store_kind="notion", edits_unattributed=True),
    )
    turns = [(t.speaker_ref, t.author_kind) for t in doc.turn_map.turns]
    # A block naming no creator is a turn of its own, of no one.
    assert turns == [(1, "person"), (2, "person"), (1, "person"), (-1, "")]
    assert doc.author == "" and doc.author_kind == "person"


def test_a_last_editor_with_no_block_of_their_own_is_marked_and_the_page_creator_not() -> None:
    b = _Blocks()
    doc = _document([b("paragraph", "A's text, B's edit.", A, editor=B)], _page(creator=A))
    assert [(p.store_id, p.edits_unattributed) for p in doc.turn_map.participants] == [
        (A["id"], False),
        (B["id"], True),
    ]


def test_an_integration_s_blocks_are_a_bot_s_turn() -> None:
    b = _Blocks()
    doc = _document([b("paragraph", "Synced status: green.", BOT)], _page(creator=BOT))
    [bot] = doc.turn_map.participants
    assert bot.non_human and bot.store_kind == "notion"
    assert [t.author_kind for t in doc.turn_map.turns] == ["bot"]
    assert doc.author_kind == "bot"


def test_a_page_without_a_meeting_is_another_document_and_no_user_id_is_in_its_metadata() -> None:
    b = _Blocks()
    status = {"id": "st", "type": "status", "status": {"name": "Done"}}
    doc = _document([b("paragraph", "Plain page.", B)], _page(Status=status))
    assert (doc.item_type, doc.turn_map.item_type) == ("other_document", "other_document")
    assert doc.turn_map.item_time is None and doc.turn_map.kind == "meeting"
    assert doc.tags == ("state:done",)
    stamped = kinds.stamp_metadata(doc)
    assert stamped == {
        "source_created_at": "2026-01-01T00:00:00+00:00",
        "source_status": "current",
        "source_item_type": "other_document",
    }
    assert not any(u["id"] in str(stamped) for u in (A, B, C))


# The lines no block writes: a meeting's section headings and a run of pictures' marker.
_MARKUP = re.compile(
    r"### (Summary|Notes|Transcript)|> \[image-only: \d+ pictures?, rationale not extracted\]"
)


def _fixtures() -> list[list[dict[str, Any]]]:
    """Every block shape the conversion knows, at depth and side by side."""
    b = _Blocks()
    meeting = b("meeting_notes", "", A, title=_rt("Sync"))
    meeting["meeting_sections"] = {
        "summary": [b("paragraph", "Agreed.", None)],
        "notes": [b("to_do", "Write it up", B, checked=True)],
        "transcript": [b("paragraph", "Ana: done", None)],
    }
    image = {"type": "image", "image": {"caption": _rt("The plan")}, "created_by": A}
    return [
        [b("heading_1", "Title", A), b("heading_3", "Sub", B), b("paragraph", "Body", A)],
        [
            b("callout", "Careful", A, b("code", "", B), icon={"type": "emoji", "emoji": "!"}),
            b("code", "select 1\n\nfrom t", B, language="sql"),
            b("equation", "", A, expression="e = mc^2"),
            {"type": "divider", "divider": {}, "created_by": B},
        ],
        [image, dict(image), b("bookmark", "", A, url="https://docs.example.com/a")],
        [b("column_list", "", A, b("column", "", A, b("paragraph", "Left", B)))],
        [b("synced_block", "", A, b("paragraph", "Copied", B)), meeting],
        [{"type": "child_database", "child_database": {}}, {"type": "audio", "audio": {}}],
        [b("to_do", "Open", A, b("bulleted_list_item", "Nested", B), checked=False)],
    ]


@pytest.mark.parametrize("blocks", _fixtures())
def test_the_spans_describe_the_markdown_page_markdown_writes(
    blocks: list[dict[str, Any]],
) -> None:
    text, spans, skipped = convert.page_markdown_spans(blocks)
    assert (text, skipped) == convert.page_markdown(blocks)
    # In order, apart, within the text; every character outside them is markup.
    ends = [0]
    for span in spans:
        assert ends[-1] <= span.char_start < span.char_end <= len(text)
        ends.append(span.char_end)
    outside = _cut(text, [(s.char_start, s.char_end) for s in spans])
    assert set(_MARKUP.sub("", outside)) <= {"\n", " ", ">"}, outside

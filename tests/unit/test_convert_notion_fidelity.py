"""A page's blocks as Markdown, pinned where the block renderer could drift: a table keeps
every cell at the table's width, a nested list its indentation at each depth, a numbered
list its numbering past a nested list, and the blocks left out are counted by type."""

from __future__ import annotations

from typing import Any

from server.knowledge.domain import convert


def _rt(text: str) -> list[dict[str, Any]]:
    return [{"type": "text", "plain_text": text, "annotations": {}, "href": None}]


def _block(kind: str, text: str = "", *children: dict[str, Any], **body: Any) -> dict:
    block: dict[str, Any] = {"type": kind, kind: {"rich_text": _rt(text), **body}}
    if children:
        block["children"] = list(children)
    return block


def _row(*cells: str) -> dict[str, Any]:
    return {"type": "table_row", "table_row": {"cells": [_rt(c) for c in cells]}}


def test_a_table_keeps_every_cell_at_the_table_s_width() -> None:
    table = {
        "type": "table",
        "table": {"table_width": 3},
        "children": [_row("Name", "Role", "Since"), _row("Ana", "Lead"), _row("Bo", "a|b", "2024")],
    }
    text, skipped = convert.page_markdown([table])
    assert text == (
        "| Name | Role | Since |\n| --- | --- | --- |\n| Ana | Lead |  |\n| Bo | a\\|b | 2024 |"
    )
    assert skipped == {}


def test_a_nested_list_keeps_its_indentation_at_each_depth() -> None:
    blocks = [
        _block(
            "bulleted_list_item",
            "top",
            _block("bulleted_list_item", "second", _block("to_do", "third", checked=True)),
            _block("numbered_list_item", "numbered under a dash"),
        ),
        _block("bulleted_list_item", "next"),
    ]
    text, _ = convert.page_markdown(blocks)
    assert text == ("- top\n  - second\n    - [x] third\n  1. numbered under a dash\n- next")


def test_a_numbered_list_keeps_its_numbering_past_a_nested_list() -> None:
    blocks = [
        _block("numbered_list_item", "one"),
        _block(
            "numbered_list_item",
            "two",
            _block("numbered_list_item", "two a"),
            _block("numbered_list_item", "two b"),
        ),
        _block("numbered_list_item", "three"),
        _block("paragraph", "Between."),
        _block("numbered_list_item", "again one"),
    ]
    text, _ = convert.page_markdown(blocks)
    assert text == (
        "1. one\n2. two\n   1. two a\n   2. two b\n3. three\n\nBetween.\n\n1. again one"
    )


def test_the_blocks_left_out_are_counted_by_type() -> None:
    blocks = [
        _block("paragraph", "Kept."),
        {"type": "pdf", "pdf": {}},
        {"type": "pdf", "pdf": {}},
        {"type": "child_database", "child_database": {"title": "Rows"}},
        {"type": "bookmark", "bookmark": {"url": "ftp://files.example.com/a"}},
        {"type": "unsupported", "unsupported": {}},
        {"type": "breadcrumb", "breadcrumb": {}},
        {"type": "child_page", "child_page": {"title": "Its own document"}},
        {"type": "", "x": {}},
    ]
    text, skipped = convert.page_markdown(blocks)
    assert text == "Kept."
    assert skipped == {
        "bookmark": 1,
        "child_database": 1,
        "pdf": 2,
        "unknown": 1,
        "unsupported": 1,
    }
    # A workspace source reads a child database's rows as documents: layout, not counted.
    _, skipped = convert.page_markdown(blocks, layout=frozenset({"child_database"}))
    assert "child_database" not in skipped

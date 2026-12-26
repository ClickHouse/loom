"""One fence stripper for JSON-shaped completions: Anthropic's JSON mode and
the memory parsers read completions through it."""

from __future__ import annotations

import json

import pytest

from server.llm.json_text import looks_truncated, salvage_objects, strip_code_fence

OBJ = '{"a": 1}'


@pytest.mark.parametrize(
    "text",
    [
        OBJ,
        f"  {OBJ}\n",
        f"```json\n{OBJ}\n```",
        f"```\n{OBJ}\n```",
        f"```json{OBJ}```",
        f"```json {OBJ} ```",
        f"\n```json\n{OBJ}\n```\n",
        f"{OBJ}\n```",
    ],
)
def test_fenced_and_bare_json_parse_the_same(text: str) -> None:
    assert strip_code_fence(text) == OBJ
    assert json.loads(strip_code_fence(text)) == {"a": 1}


def test_edge_inputs() -> None:
    assert strip_code_fence("```") == ""
    assert strip_code_fence("") == ""
    assert strip_code_fence(None) == ""  # type: ignore[arg-type]
    # A backtick inside the payload survives.
    assert strip_code_fence('```json\n{"a": "`x`"}\n```') == '{"a": "`x`"}'


CUT = (
    '```json\n{"kinds": [{"row": "N1", "kind": "decision"}], "links": [{"from": "S1", '
    '"to": "N1", "quote": "a"}, {"from": "S2", "to": "N1", "quo'
)


def test_salvage_objects_keeps_the_complete_items_of_a_key() -> None:
    assert salvage_objects(CUT, "kinds") == [{"row": "N1", "kind": "decision"}]
    assert salvage_objects(CUT, "links") == [{"from": "S1", "to": "N1", "quote": "a"}]


def test_salvage_objects_without_a_complete_item_is_none() -> None:
    assert salvage_objects('{"links": [{"from": "S1", "to"', "links") is None
    assert salvage_objects('{"links": []}', "links") is None
    assert salvage_objects('{"kinds": []}', "links") is None


def test_salvage_objects_stops_at_an_object_the_parser_refuses() -> None:
    """Fails when an item nested past the parser's depth, or one holding an integer past
    its digit limit, raises out of the salvage: the complete items before it are kept."""
    deep = '{"kinds": [{"row": "N1"}, {"row": ' + "[" * 100_000
    assert salvage_objects(deep, "kinds") == [{"row": "N1"}]
    digits = '{"kinds": [{"row": "N1"}, {"row": ' + "9" * 5000 + '}, {"row": "N3"}'
    assert salvage_objects(digits, "kinds") == [{"row": "N1"}]


def test_looks_truncated() -> None:
    assert looks_truncated(CUT)
    assert not looks_truncated('{"kinds": [], "links": []}')
    assert not looks_truncated("no json here")

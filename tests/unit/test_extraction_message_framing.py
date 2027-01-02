"""Chunk banners are not facts.

A part header such as "Part 2 of 61 of the document" is message framing.
The prompt refuses it, and the parser drops a fact whose value is that
banner. A fact that names a chapter or a part of a work stays.
"""

from __future__ import annotations

import json
import re

from server.memory.app.extract import EXTRACTION_PROMPT_VERSION
from server.memory.app.extract.parse import _parse_fact_list
from server.memory.domain.extraction_prompts import (
    _EXTRACTION_SYSTEM_PROMPT,
    compact_extraction_prompt,
)


def _block(prompt: str) -> str:
    start = prompt.index("DO NOT extract:")
    block = prompt[start : prompt.index("PRESERVE USER", start)]
    return re.sub(r"\s+", " ", block)


def test_prompt_refuses_message_framing_and_reading_progress() -> None:
    for prompt in (_EXTRACTION_SYSTEM_PROMPT, compact_extraction_prompt(_EXTRACTION_SYSTEM_PROMPT)):
        block = _block(prompt)
        assert "Message framing and reading progress" in block
        assert "part or page counters" in block
        assert "Part 2 of 61 of the document" in block
        assert "title or author" in block
        assert "chapter" in block
    assert EXTRACTION_PROMPT_VERSION == "extraction-v2"


def _reply(*values: str) -> str:
    return json.dumps(
        {
            "facts": [
                {"key": f"k{i}", "value": value, "tags": [], "entities": []}
                for i, value in enumerate(values)
            ]
        }
    )


_BANNERS = (
    "User is reading Part 2 of 61 of the document Novel-10356, "
    "which includes topics such as ships and storms.",
    "The user is viewing page 4 of 40.",
    "User is sharing chunk 12 of the file notes.txt.",
    "user is sending section 3 of the document draft.",
    "USER  IS   READING   PART  17 OF   47 of the document X.",
)

_KEPT = (
    "User is reading part 2 of Dune and prefers the political chapters.",
    "User is reading chapter 3 of the novel and finds the siege slow.",
    "User finished part 2 of the certification exam with a score of 90.",
    "The second part of the document covers the siege of Vienna.",
    "User prefers the later chapters of the book.",
)


def test_parse_drops_chunk_banners_and_keeps_parts_and_chapters() -> None:
    discards: list[str] = []
    facts = _parse_fact_list(_reply(*_BANNERS, *_KEPT), discards=discards)
    assert [fact.value for fact in facts] == list(_KEPT)
    assert discards == [f"message_framing:k{i}" for i in range(len(_BANNERS))]


def test_parse_drops_a_banner_when_discards_are_not_collected() -> None:
    facts = _parse_fact_list(
        _reply(
            "User is reading Part 2 of 61 of the document Novel-10356.",
            "User is reading chapter 4 and liked the ending.",
        )
    )
    assert [fact.value for fact in facts] == ["User is reading chapter 4 and liked the ending."]

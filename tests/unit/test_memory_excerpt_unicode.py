"""A memory value in any script is excerpted, embedded and keyword-indexed as its own
characters: `build_excerpt` reads the `\\uXXXX` escapes of the stored JSON back, while the
stored value and its content hash keep the escaped form.

`ESCAPED_TEXT_RE2`, the pattern `memory.reindex` finds a search document with escaped
text by, and `clipped_sql`, the length the namespace audit and the mentor clip a value at,
are held to the same answer as `readable_json`, in Python and in ClickHouse.
"""

from __future__ import annotations

import json
import re
from typing import Any

import pytest

from server.core import bm25
from server.core.hashing import sha256_value, sha256_value_json
from server.memory.domain import served_label
from server.memory.domain.embed_text import embedding_texts
from server.memory.domain.excerpt import (
    ESCAPED_TEXT_RE2,
    EXCERPT_LIMIT,
    build_excerpt,
    clipped_sql,
    readable_excerpt,
    readable_json,
)
from tests.unit import clickhouse_local
from tests.unit.clickhouse_local import CLICKHOUSE

# The same note in Chinese, Thai, Russian and accented French.
VALUES = {
    "zh": "他补充道，新的缓存策略下周上线。",
    "th": "ทีมตัดสินใจย้ายฐานข้อมูลในสัปดาห์หน้า",
    "ru": "Команда перенесла релиз на пятницу.",
    "fr": "L'équipe a déplacé la réunion à vendredi, café compris.",
}
KEY = "release_note"


@pytest.mark.parametrize("value", VALUES.values(), ids=VALUES.keys())
def test_the_excerpt_and_the_embed_text_hold_the_characters(value: str) -> None:
    stored = json.dumps(value)
    assert "\\u" in stored  # what the value column holds

    excerpt, embed_text, key_text = embedding_texts("semantic", value, stored, KEY)

    assert excerpt == f"{json.dumps(value, ensure_ascii=False)} (#{KEY})"
    assert embed_text == excerpt and value in excerpt and "\\u" not in excerpt
    assert key_text == "release note"


@pytest.mark.parametrize("value", VALUES.values(), ids=VALUES.keys())
def test_the_excerpt_terms_are_the_words_a_query_sends(value: str) -> None:
    terms = bm25.query_tokens(build_excerpt(json.dumps(value), memory_key=KEY), min_len=3)
    words = bm25.query_tokens(value, min_len=3)

    assert words and set(words) <= set(terms)
    assert not any(re.fullmatch(r"u[0-9a-f]{4}\w*", t) for t in terms)


def test_an_object_value_keeps_its_json_and_reads_its_characters() -> None:
    value = {"owner": "Zoë", "plan": ["日本語の文書", "naïve 😀"]}
    stored = json.dumps(value)

    assert build_excerpt(stored) == json.dumps(value, ensure_ascii=False)
    assert json.loads(build_excerpt(stored)) == value


def test_the_content_hash_is_the_same_for_either_json_form() -> None:
    # `content_sha256`, `verified_sha256` and `if_match_sha256` hash the decoded value, not
    # the excerpt or the stored text.
    value = VALUES["ru"]
    assert sha256_value_json(json.dumps(value)) == sha256_value(value)
    assert sha256_value_json(json.dumps(value, ensure_ascii=False)) == sha256_value(value)


def test_an_ascii_excerpt_is_the_stored_json_cut_as_before() -> None:
    stored = json.dumps('a "quoted" line\nwith a tab\t and a bell \x07 ' * 60)

    suffix = f" (#{KEY})"
    assert build_excerpt(stored, memory_key=KEY) == stored[: EXCERPT_LIMIT - len(suffix)] + suffix
    assert build_excerpt(stored) == stored[:EXCERPT_LIMIT]


@pytest.mark.parametrize("char", ["中", "ж", "é", "😀"])
def test_a_long_value_is_cut_at_the_limit_in_characters(char: str) -> None:
    stored = json.dumps(char * 5000)

    excerpt = build_excerpt(stored, memory_key=KEY)

    assert len(excerpt) == EXCERPT_LIMIT
    assert excerpt == ('"' + char * 5000)[: EXCERPT_LIMIT - len(f" (#{KEY})")] + f" (#{KEY})"


@pytest.mark.parametrize(
    "text",
    [
        json.dumps("a path \\u044f, written with its backslash"),  # the text `\u044f`
        json.dumps("a lone \ud800 surrogate"),  # UTF-8 cannot carry it
        json.dumps("a control \x01 and \x7f"),
        "plain text of a procedure, \\u044f",  # no JSON
        '"no escape at all"',
    ],
)
def test_text_with_no_escape_to_read_back_is_kept(text: str) -> None:
    assert readable_json(text) == text


def test_a_clipped_excerpt_reads_back_up_to_an_escape_cut_short() -> None:
    assert readable_json('"\\u044f\\u043d\\u0442\\u0430') == '"янта'
    assert readable_json('"\\u044f\\u04') == '"я\\u04'
    assert readable_json('"\\ud83d\\ude00\\ud83d') == '"😀\\ud83d'


@pytest.mark.parametrize("situation", ["Сборка падает, see \\u044f", "[prod] deploy, see \\u044f"])
def test_a_procedure_is_excerpted_and_printed_as_its_own_text(situation: str) -> None:
    # A procedure's text is no JSON, whatever it opens with: its backslash is written.
    value = {"situation": situation, "steps": ["перезапусти"]}

    excerpt, embed_text, _ = embedding_texts("procedural", value, json.dumps(value), "deploy")

    assert excerpt == embed_text == f"{situation}\nперезапусти (#deploy)"
    assert readable_excerpt(excerpt, memory_type="procedural", memory_key="deploy") == excerpt
    printed = served_label.text(excerpt, "", "procedural", json_text=True, memory_key="deploy")
    assert printed == excerpt


def test_a_procedures_excerpt_cut_from_its_json_reads_back() -> None:
    value = {"situation": "Сборка падает", "steps": ["перезапусти", "проверь"]}
    cut = build_excerpt(json.dumps(value), memory_key="deploy", read_escapes=False)

    readable = readable_excerpt(cut, memory_type="procedural", memory_key="deploy")

    assert readable == f"{json.dumps(value, ensure_ascii=False)} (#deploy)"


def test_a_model_facing_excerpt_reads_back_and_keeps_its_key() -> None:
    stored = json.dumps("Code word: янтарь") + " (#code_word)"

    readable = readable_excerpt(stored, memory_type="semantic", memory_key="code_word")
    assert readable == '"Code word: янтарь" (#code_word)'


def _samples() -> list[str]:
    texts = [json.dumps(v) for v in VALUES.values()]
    texts += [json.dumps(v)[:n] for v in VALUES.values() for n in (1, 4, 7, 9, 13)]
    texts += [
        json.dumps({"k": "Zoë"}),
        json.dumps(["😀"]),
        json.dumps("\\\\u00e9 then é"),
        json.dumps("a lone \udc00"),
        json.dumps("\ud83d a high half then an escape é"),
        json.dumps("control \x1b[31m red"),
        json.dumps("plain"),
        '"\\\\\\u00e9"',
        '"\\\\\\\\u00e9"',
        "Сборка, see \\u044f",
        "",
    ]
    return texts


@pytest.mark.parametrize("text", _samples())
def test_the_reindex_pattern_finds_what_the_excerpt_reads_back(text: str) -> None:
    found: Any = re.search(ESCAPED_TEXT_RE2, text)

    assert bool(found) == (readable_json(text) != text)


@pytest.mark.skipif(CLICKHOUSE is None, reason="needs the clickhouse binary")
def test_clickhouse_finds_what_the_excerpt_reads_back() -> None:
    # The pattern bound as a parameter, as `memory.reindex` sends it to `match`.
    texts = _samples()
    rows = clickhouse_local.run(
        [],
        "SELECT match(t, {escaped:String}) AS found"
        " FROM (SELECT arrayJoin({texts:Array(String)}) AS t)",
        {"escaped": ESCAPED_TEXT_RE2, "texts": texts},
    )

    assert [bool(r["found"]) for r in rows] == [readable_json(t) != t for t in texts]


@pytest.mark.skipif(CLICKHOUSE is None, reason="needs the clickhouse binary")
def test_clickhouse_clips_a_value_at_the_characters_the_excerpt_reads() -> None:
    # Each stored JSON text is clipped at one character under its readable length, not at it.
    texts = [t for t in _samples() if t.startswith(('"', "{", "["))]
    texts += [json.dumps(c * 1500) for c in ("中", "ж", "😀", "a")]
    texts += [json.dumps("\\u044f" * 300)]  # the text `\u044f`, written: no escape read back
    pairs = [(t, len(readable_json(t)) - over) for t in texts for over in (1, 0)]
    rows = clickhouse_local.run(
        [],
        f"SELECT {clipped_sql('t', 'clip')} AS clipped FROM ("
        " SELECT p.1 AS t, p.2 AS clip"
        " FROM (SELECT arrayJoin(arrayZip({texts:Array(String)}, {clips:Array(UInt32)})) AS p))",
        {"texts": [t for t, _ in pairs], "clips": [c for _, c in pairs]},
    )

    assert [bool(r["clipped"]) for r in rows] == [len(readable_json(t)) > c for t, c in pairs]

"""The memory excerpt: the clipped "value (#key)" string a memory row is
embedded and lexically searched by, and the clip it is held to. The write
handlers build it; the mentor and the served-duplicate check read the same
limit and shape.

The stored value is JSON with every non-ASCII character escaped (`\\u4ed6`), and
every content hash is taken over that form. The excerpt reads those escapes back
(`readable_json`), so the embedder, the term views and a reader see the characters.
"""

from __future__ import annotations

import json
import re
from collections.abc import Collection

from server.memory.domain.import_keys import is_import_key
from server.memory.domain.procedural_contract import PROCEDURAL_TYPE
from server.settings import settings

EXCERPT_LIMIT = 1200
# What opens the ` (#key)` an excerpt ends with.
_KEY_OPENS = " (#"


def excerpt_value(excerpt: str, key: str) -> str:
    """The value without the search key, with real line breaks for a JSON string."""
    # A pack may already have moved the key to the citation before fitting the line.
    text = excerpt.removesuffix(f" (#{key})") if key else excerpt
    if not text.startswith('"'):
        return text
    # A clip can end inside an escape. Decode only complete escapes, keeping
    # the trailing fragment and any lone surrogate as written.
    if text.endswith('"'):
        try:
            return str(json.loads(text)).encode("utf-8", "backslashreplace").decode()
        except ValueError:
            pass  # A clipped string may end at an escaped quote.
    return JSON_ESCAPE.sub(_string_escape, text[1:])


def _string_escape(match: re.Match[str]) -> str:
    try:
        value = str(json.loads(f'"{match[0]}"'))
    except ValueError:
        return match[0]
    return match[0] if len(value) == 1 and 0xD800 <= ord(value) <= 0xDFFF else value


def query_snippet(
    excerpt: str, terms: Collection[str], chars: int, *, value: str | None = None, key: str = ""
) -> str:
    """Keep the matching part of the value, or the stored prefix on a lexical miss."""
    if len(excerpt) <= chars and value is None:
        return excerpt
    # The client CLI uses excerpts without the server tokenizer.
    from server.knowledge.domain.snippet import sentence_window

    text = value if value is not None else excerpt_value(excerpt, key)
    # Both cut marks count against the limit.
    span = sentence_window(text, chars=chars - 2, terms=terms) if chars > 2 else None
    if span is None:
        if len(excerpt) <= chars:
            return excerpt
        return excerpt[: chars - 1].removesuffix("\r") + "…"
    if len(text) <= chars:
        return text
    start, end = span
    return ("…" if start else "") + text[start:end] + ("…" if end < len(text) else "")


# The most characters one character takes in the stored JSON: a surrogate pair,
# `\ud83d\ude00`.
_ESCAPED_WIDTH = 12

# One escape of JSON text as `json.dumps` writes it: a surrogate pair, one `\uXXXX` code
# unit, or any other two-character escape. Each backslash starts an escape, so the `u` after
# an escaped backslash (`\\u00e9`, the text `\u00e9`) is never read as one.
JSON_ESCAPE = re.compile(
    r"\\u(d[89ab][0-9a-f]{2})\\u(d[c-f][0-9a-f]{2})|\\u([0-9a-f]{4})|\\.",
    re.IGNORECASE | re.DOTALL,
)

# RE2 of the hex after the `\u` of an escape `readable_json` reads back: a code point from
# U+0080 that is no surrogate, or a surrogate pair. `tests/unit/test_memory_excerpt_unicode.py`
# checks the patterns below against `readable_json`, in Python and in ClickHouse.
_READ_BACK_HEX = (
    r"(?i:00[89a-f][0-9a-f]|0[1-9a-f][0-9a-f]{2}|[1-9a-ce-f][0-9a-f]{3}|d[0-7][0-9a-f]{2}"
    r"|d[89ab][0-9a-f]{2}\\ud[c-f][0-9a-f]{2})"
)
# RE2 (ClickHouse `match`) true of JSON text that holds an escape `readable_json` reads back,
# one after an even run of backslashes.
ESCAPED_TEXT_RE2 = r'^["\[{](?:(?s:.*)[^\\])?(?:\\\\)*\\u' + _READ_BACK_HEX
# RE2 of one escape, its groups what `readable_json` keeps of it: an escape of any character
# but `u` (`\\`, `\"`) whole in group 1, an escape it reads back as the `u` alone in group 2.
# Any other `\uXXXX` matches neither and stays as written.
_KEPT_RE2 = r"(\\[^u])|\\(u)" + _READ_BACK_HEX


def clipped_sql(column: str, limit: str) -> str:
    """ClickHouse SQL true when the JSON text in `column`, as a value is stored, runs past
    `limit` characters as `readable_json` reads it: each escape it reads back one character,
    every other escape as written. The stored length, never the shorter, is tested first, so
    a short value's text is not read."""
    pattern = _KEPT_RE2.replace("\\", "\\\\")  # as a string literal
    return (
        f"(length({column}) > {limit}"
        f" AND lengthUTF8(replaceRegexpAll({column}, '{pattern}', '\\\\1\\\\2')) > {limit})"
    )


def build_excerpt(
    serialized_value: str,
    *,
    memory_key: str = "",
    is_answer: bool = False,
    read_escapes: bool = True,
) -> str:
    """The string we embed and lexically search against, cut from the stored JSON
    with its non-ASCII characters as themselves (`readable_json`). `read_escapes=False`
    cuts the text as it is written, escapes and all: a procedure's text, which is no JSON,
    or the stored JSON as N-1 cuts it (`shared.source_excerpt`).

    Value-first format `"value (#key)"`: the key gives the embedder the
    relationship framing the value alone often lacks, while the value
    stays in front so short keys don't dominate short queries. Empty
    memory_key falls back to value-only, and so does an import key
    (`is_import_key`): its hex frames nothing.

    `is_answer` (extractor set `question_topic`) raises the excerpt
    ceiling to `memory_structured_answer_excerpt_limit` under
    `memory_capture_structured_answers`, so a long/enumerated answer
    survives whole in the excerpt the reader surfaces. Never touches the
    full verbatim value column.
    """
    limit = EXCERPT_LIMIT
    if (
        is_answer
        and settings.memory_capture_structured_answers
        and settings.memory_structured_answer_excerpt_limit > limit
    ):
        limit = settings.memory_structured_answer_excerpt_limit
    # Only the head the clip keeps is read back: a long value costs no more than a short one.
    text = (
        readable_json(serialized_value[: limit * _ESCAPED_WIDTH])
        if read_escapes
        else serialized_value
    )
    if memory_key and not is_import_key(memory_key):
        suffix = f"{_KEY_OPENS}{memory_key})"
        return text[: max(0, limit - len(suffix))] + suffix
    return text[:limit]


def cut_openings(serialized_value: str) -> list[str]:
    """What an excerpt of `serialized_value`, a short value of ASCII text, opens with when
    its key's suffix leaves no room for all of it (`build_excerpt`): each part of the value,
    from none of it on, and the start of the suffix. Such an excerpt is `EXCERPT_LIMIT`
    characters or longer, and one that holds the whole value opens with that."""
    return [serialized_value[:n] + _KEY_OPENS for n in range(len(serialized_value))]


def readable_json(text: str) -> str:
    """`text`, JSON as `json.dumps` writes it, with each `\\uXXXX` escape of a character
    outside ASCII read back to the character, as `ensure_ascii=False` writes it. A control
    character, a lone surrogate (which UTF-8 cannot carry) and an escape cut short at the
    end stay as written, so a clipped excerpt reads too. Text that does not open as a JSON
    string, object or array is returned as it is; a caller that knows its text is no JSON
    (`build_excerpt(read_escapes=False)`) does not call it."""
    if "\\u" not in text or not text.startswith(('"', "{", "[")):
        return text
    return JSON_ESCAPE.sub(_character, text)


def _character(escape: re.Match[str]) -> str:
    """The character one `JSON_ESCAPE` match stands for, or the match as written."""
    high, low, unit = escape.groups()
    if high:
        return chr(0x10000 + ((int(high, 16) - 0xD800) << 10) + int(low, 16) - 0xDC00)
    code = int(unit, 16) if unit else 0
    return chr(code) if code >= 0x80 and not 0xD800 <= code <= 0xDFFF else escape[0]


def readable_excerpt(excerpt: str, *, memory_type: str, memory_key: str = "") -> str:
    """A row's search excerpt as a reader sees it (`readable_json`), its ` (#memory_key)`
    kept. A procedural row's excerpt is its procedure's text, which is no JSON and is kept as
    written (`embedding_texts`), unless it opens with `{`: then it was cut from the
    procedure's stored JSON object."""
    if memory_type == PROCEDURAL_TYPE and not excerpt.startswith("{"):
        return excerpt
    suffix = f" (#{memory_key})" if memory_key else ""
    if suffix and excerpt.endswith(suffix):
        return readable_json(excerpt.removesuffix(suffix)) + suffix
    return readable_json(excerpt)

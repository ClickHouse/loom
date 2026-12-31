"""The window a snippet serves of a passage (`server.knowledge.domain.snippet.window`):
around the literal, else the most query words, else the head, at most `chars` long, its
ends on whitespace and never inside a `\\r\\n` pair."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

from server.knowledge.domain.snippet import Window, window
from server.memory.domain.excerpt import EXCERPT_LIMIT, build_excerpt, excerpt_value, query_snippet
from server.memory.domain.recall import query_tokens
from tests._inner_run import run_inner
from tests.fixtures.read_surface import WHOLE_ID_NEEDLE

_WORDS = "lorem ipsum dolor sit amet "


def test_a_client_can_read_a_short_excerpt_without_the_server_tokenizer() -> None:
    # Run in a fresh interpreter because this test module already imported the tokenizer.
    code = """
import sys
sys.modules["server.core.bm25"] = None
from server.memory.domain.excerpt import query_snippet
assert query_snippet("short note", (), 40) == "short note"
"""
    done = run_inner([sys.executable, "-c", code], cwd=Path(__file__).resolve().parents[2])
    assert done.returncode == 0, done.stdout + done.stderr


def test_memory_snippet_keeps_the_code_lines_with_the_most_distinct_terms():
    terms = query_tokens("how does src/net.py set retry_delay?")
    code = "# set src/net.py\r\n    retry_delay = backoff(attempt)"
    text = "set " * 90 + "\r\n" + code + "\r\n" + "details " * 40
    assert query_snippet(text, terms, 76) == f"…{code}…"


def test_a_larger_window_keeps_a_match_beyond_the_stored_clip():
    text = _WORDS * 50 + "Use retry_delay."
    clip = text[:1200]
    assert query_snippet(clip, query_tokens("retry_delay"), 1500, value=text) == text
    assert query_snippet(clip, query_tokens("timeout"), 1500, value=text) == clip


def test_memory_snippet_matches_terms_beside_unicode_punctuation():
    text = _WORDS * 5 + "Use “timeout” here."
    assert "“timeout”" in query_snippet(text, query_tokens("timeout"), 40)


def test_memory_snippet_falls_back_to_the_hit_prefix_and_leaves_short_text_alone():
    terms = query_tokens("queue_timeout")
    clip = _WORDS * 10 + " (#queue_timeout)"
    assert query_snippet(clip, terms, 50, key="queue_timeout") == clip[:49] + "…"
    assert query_snippet(clip, terms, 50, value="Different words. " * 60) == clip[:49] + "…"
    assert query_snippet("short note", terms, 40) == "short note"


@pytest.mark.parametrize("size", [40, 41, 100, 399, 4000])
def test_memory_snippet_counts_cut_marks_and_keeps_a_single_long_line_bounded(size):
    text = "界" * size + " retry_delay " + "界" * size
    excerpt = query_snippet(text, query_tokens("retry_delay"), size)
    assert "retry_delay" in excerpt
    assert excerpt.startswith("…") and excerpt.endswith("…")
    assert len(excerpt) <= size


def _filler(length: int) -> str:
    return (_WORDS * (length // len(_WORDS) + 1))[:length]


def _placed(text: str, at: int, part: str) -> str:
    """`text` with `part` written over it from offset `at`."""
    return text[:at] + part + text[at + len(part) :]


def _on_whitespace(text: str, w: Window) -> bool:
    return (w.start == 0 or text[w.start - 1].isspace()) and (
        w.end == len(text) or text[w.end].isspace()
    )


def _cut(text: str, chars: int, *, needles=(), whole=False, terms=()) -> Window:
    return window(text, chars=chars, needles=needles, whole=whole, terms=terms)


def test_a_needle_late_in_the_passage_is_in_the_window_whose_ends_are_on_whitespace():
    text = _placed(_filler(1_200), 899, f" {WHOLE_ID_NEEDLE} ")
    w = _cut(text, 300, needles=(WHOLE_ID_NEEDLE,))
    assert w.end - w.start <= 300
    assert w.start <= 900 and 900 + len(WHOLE_ID_NEEDLE) <= w.end
    assert _on_whitespace(text, w)


def test_the_needle_matches_in_any_case():
    text = _placed(_filler(1_200), 599, f" {WHOLE_ID_NEEDLE.upper()} ")
    w = _cut(text, 100, needles=(WHOLE_ID_NEEDLE,))
    assert w.start <= 600 < w.end


def test_a_whole_identifier_skips_the_decoy_that_extends_it():
    text = _placed(_filler(1_200), 199, f" {WHOLE_ID_NEEDLE}3 ")
    text = _placed(text, 899, f" {WHOLE_ID_NEEDLE} ")
    whole = _cut(text, 100, needles=(WHOLE_ID_NEEDLE,), whole=True)
    assert whole.start <= 900 < whole.end
    loose = _cut(text, 100, needles=(WHOLE_ID_NEEDLE,))
    assert loose.start <= 200 < loose.end


def test_without_a_needle_the_window_holds_the_most_query_words():
    text = _placed(_filler(1_200), 99, " kestrel ")
    text = _placed(text, 999, " osprey ")
    both = _cut(text, 1_000, terms=("kestrel", "osprey"))
    assert both.start <= 100 and 1_000 + len("osprey") <= both.end
    earlier = _cut(text, 300, terms=("kestrel", "osprey"))
    assert earlier.start <= 100 < earlier.end and earlier.end <= 1_000


def test_more_distinct_words_win_over_an_earlier_window():
    text = _placed(_filler(1_200), 99, " kestrel ")
    text = _placed(text, 699, " kestrel osprey ")
    w = _cut(text, 100, terms=("kestrel", "osprey"))
    assert w.start <= 700 and 715 <= w.end


def test_a_word_inside_unspaced_chinese_text_is_in_the_window():
    # Fullwidth punctuation ends no run, so the whole passage is one run of
    # `splitByNonAlpha`: the window finds the word as the lexical leg splits it.
    filler = "今天天气很好，我们一起去公园散步。"
    text = filler * 40 + "他们的研究发表在期刊上。" + filler * 10
    w = _cut(text, 100, terms=("研究",))
    assert w.end - w.start <= 100
    assert "研究" in text[w.start : w.end]
    assert "研究" in query_snippet(text, query_tokens("研究"), 100)


def test_no_query_word_gives_the_head():
    text = _filler(1_200)
    w = _cut(text, 300, terms=("kestrel",))
    assert w.start == 0 and 150 <= w.end <= 300
    assert _on_whitespace(text, w)


def test_a_needle_longer_than_the_window_gives_its_first_characters():
    needle = "q" * 500
    text = _placed(_filler(1_200), 400, needle)
    assert _cut(text, 300, needles=(needle,)) == Window(400, 700)


def test_a_short_text_is_served_whole():
    text = _filler(300)
    assert _cut(text, 300, needles=("nothing",)) == Window(0, 300)
    assert _cut(text, 4_000) == Window(0, 300)


@pytest.mark.parametrize("chars", range(40, 200, 7))
@pytest.mark.parametrize("at", [0, 37, 250, 611, 1_150])
def test_a_crlf_pair_is_never_split(chars: int, at: int):
    text = _placed("one line\r\n" * 130, at, WHOLE_ID_NEEDLE)
    for needles in ((WHOLE_ID_NEEDLE,), ()):
        w = _cut(text, chars, needles=needles)
        assert w.end - w.start <= chars
        assert text[w.start - 1 : w.start + 1] != "\r\n" or w.start == 0
        assert text[w.end - 1 : w.end + 1] != "\r\n"


def test_a_word_after_an_escaped_newline_in_a_clipped_string() -> None:
    value = "Preamble. " * 60 + "\nbackoff = 3. " + "Other. " * 100
    clip = build_excerpt(json.dumps(value), memory_key="k")
    assert len(clip) == EXCERPT_LIMIT
    assert "backoff = 3." in query_snippet(clip, query_tokens("backoff"), 80, key="k")
    assert excerpt_value(r'"a\nword\u0', "") == "a\nword\\u0"
    assert excerpt_value(r'"a\\nword\"', "") == 'a\\nword"'

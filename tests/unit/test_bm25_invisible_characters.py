from collections.abc import Callable

import pytest

from server.core import bm25


@pytest.mark.parametrize("char", ["\u00ad", "\u200b", "\u2060", "\ufeff"])
@pytest.mark.parametrize("tokenize", [bm25.query_tokens, bm25.run_tokens])
def test_query_terms_ignore_invisible_characters(
    tokenize: Callable[..., list[str]], char: str
) -> None:
    assert tokenize(f"click{char}house", min_len=3) == ["clickhouse"]


@pytest.mark.parametrize("char", ["\u00ad", "\u200b", "\u2060", "\ufeff"])
def test_joined_words_ignore_invisible_characters(char: str) -> None:
    text = f"\u4f7f\u7528Click{char}House"
    joined = bm25.joined_words(text, min_len=3)
    assert "clickhouse" in joined
    assert set(joined) <= set(bm25.query_tokens(text, min_len=3))


def test_zero_width_space_marks_a_thai_word_boundary() -> None:
    text = "ตา\u200bกลม"
    assert bm25.query_tokens(text, min_len=3) == ["ตา", "กลม"]
    assert bm25.joined_words(text, min_len=3) == ["ตา", "กลม"]

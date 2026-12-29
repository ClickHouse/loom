import pytest

from server.core import bm25


@pytest.mark.parametrize("char", ["\u00ad", "\u200b", "\u2060", "\ufeff"])
@pytest.mark.parametrize("tokenize", [bm25.query_tokens, bm25.run_tokens])
def test_query_terms_ignore_invisible_characters(tokenize, char):
    assert tokenize(f"click{char}house", min_len=3) == ["clickhouse"]

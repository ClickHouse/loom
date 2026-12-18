"""The document-set filter: the bounds of a literal matched as a whole identifier, the
Python matcher, the terms a statement filters by, and what those terms keep when they
run on clickhouse-local."""

from __future__ import annotations

import re

import pytest

from server.knowledge.domain import docset
from server.knowledge.domain.docset import (
    HOLDS_NEEDLE,
    WHOLE_MATCH,
    DocSetFilter,
    docset_sql,
    whole_identifier_bounds,
    whole_identifier_regex,
)
from tests.fixtures.read_surface import WHOLE_ID_DECOY, WHOLE_ID_MATCH, WHOLE_ID_NEEDLE
from tests.unit import clickhouse_local
from tests.unit.clickhouse_local import CLICKHOUSE

needs_clickhouse = pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")

GUARD = "hasAllTokens(content_lc, {inner:Array(String)})"

# (needle, text, whether the needle is whole in the text): the fixture set, then the edges
# of the identifier rule, then needles whose characters are regular-expression syntax.
CASES = [
    *((WHOLE_ID_NEEDLE, text, True) for text in WHOLE_ID_MATCH),
    *((WHOLE_ID_NEEDLE, text, False) for text in WHOLE_ID_DECOY),
    (WHOLE_ID_NEEDLE, "foo.x-ab-12", False),
    (WHOLE_ID_NEEDLE, "x-ab-12: next", True),
    (WHOLE_ID_NEEDLE, "x-ab-12:b", False),
    (WHOLE_ID_NEEDLE, "x-ab-12é", True),
    (WHOLE_ID_NEEDLE, "éx-ab-12", True),
    (WHOLE_ID_NEEDLE, "_x-ab-12", False),
    (WHOLE_ID_NEEDLE, "x-ab-12_", False),
    (WHOLE_ID_NEEDLE, "line one\nx-ab-12\nline three", True),
    ("v1.2", "release v1.2 is out", True),
    ("v1.2", "release v1x2 is out", False),
    ("v1.2", "release v1.23 is out", False),
    ("(a)", "call (a) now", True),
    ("(a)", "call x(a)y now", True),
    ("-flag", "run with -flag set", True),
    ("-flag", "run with x-flag set", False),
    ("-flag", "run with .-flag set", True),
    ("-flag", "run with -flags set", False),
    (".env", "copy .env here", True),
    (".env", "copy a.env here", False),
    (".env", "copy ..env here", True),
    ("ns:", "the ns: prefix", True),
    ("ns:", "the ns:key prefix", False),
    ("ns:", "the ns:_ prefix", True),
    ("a+b*", "sum a+b* here", True),
    ("a+b*", "sum aab here", False),
]


def _whole(needle: str, text: str) -> bool:
    return re.search(whole_identifier_regex(needle), text.lower()) is not None


def test_the_fixture_needle_is_whole_in_its_matches_and_not_in_its_decoys() -> None:
    """Fails when a case, a parenthesis or a closing full stop stops a match, or when a
    longer identifier around the needle lets one through."""
    assert all(_whole(WHOLE_ID_NEEDLE, text) for text in WHOLE_ID_MATCH)
    assert not any(_whole(WHOLE_ID_NEEDLE, text) for text in WHOLE_ID_DECOY)


@pytest.mark.parametrize(("needle", "text", "whole"), CASES)
def test_the_python_matcher_follows_the_identifier_rule(
    needle: str, text: str, whole: bool
) -> None:
    """An identifier character is an ASCII letter, a digit, '_' or '-', and '.' or ':'
    before a letter or digit. Fails when a bound lets the needle continue into one, or
    refuses a neighbour that is none."""
    assert _whole(needle, text) is whole


def test_the_bounds_follow_the_needle_edges() -> None:
    """Each edge's bound depends on the character there: fails when an edge that cannot
    continue gets a bound, or one that can gets the wrong one."""
    assert whole_identifier_bounds("x-ab-12") == (
        docset._LEFT_AFTER_ALNUM,
        docset._RIGHT_AFTER_WORD,
    )
    assert whole_identifier_bounds("-flag_") == (
        docset._LEFT_AFTER_OTHER,
        docset._RIGHT_AFTER_WORD,
    )
    assert whole_identifier_bounds(".env:") == (docset._LEFT_AFTER_OTHER, docset._RIGHT_AFTER_DOT)
    assert whole_identifier_bounds("(a)") == ("", "")
    assert whole_identifier_bounds("._x é") == ("", "")
    assert whole_identifier_bounds("é") == ("", "")
    assert whole_identifier_bounds(".") == ("", docset._RIGHT_AFTER_DOT)
    # An upper-case edge is a letter, as its lower case is.
    assert whole_identifier_bounds("X-AB-12") == whole_identifier_bounds("x-ab-12")


def test_no_literal_is_no_term() -> None:
    """Fails when a request without a literal, or with the flag alone, carries a term."""
    assert docset_sql(DocSetFilter()) == ([], {})
    assert docset_sql(DocSetFilter(contains_whole=True)) == ([], {})


def test_a_literal_keeps_the_guard_and_the_position_term() -> None:
    """Without the flag the terms are the guard on the inner tokens and the position
    term, in that order, and nothing else: fails when the unflagged statement changes."""
    assert docset_sql(DocSetFilter(contains="error-42-abc")) == (
        [GUARD, HOLDS_NEEDLE],
        {"needle": "error-42-abc", "inner": ["42"]},
    )
    assert docset_sql(DocSetFilter(contains="error-42")) == ([HOLDS_NEEDLE], {"needle": "error-42"})


def test_a_whole_literal_adds_the_bounded_match_last() -> None:
    """The flag adds the match after the position term, with the bounds as parameters
    and the needle bound once: fails when the needle is lowered, escaped or spliced in
    Python, or the match is put before the term that prunes."""
    where, params = docset_sql(DocSetFilter(contains="Error-42-abc", contains_whole=True))
    assert where == [GUARD, HOLDS_NEEDLE, WHOLE_MATCH]
    left, right = whole_identifier_bounds("Error-42-abc")
    assert params == {"needle": "Error-42-abc", "inner": ["42"], "whole_l": left, "whole_r": right}
    assert [name for name, value in params.items() if "rror" in str(value)] == ["needle"]


def test_a_whole_literal_whose_edges_cannot_continue_is_the_position_term() -> None:
    """A needle whose two edges are no identifier characters matches whole wherever it
    matches: fails when its statement evaluates a match that keeps every row."""
    assert docset_sql(DocSetFilter(contains="(a)", contains_whole=True)) == (
        [GUARD, HOLDS_NEEDLE],
        {"needle": "(a)", "inner": ["a"]},
    )


@needs_clickhouse
def test_clickhouse_keeps_what_the_python_matcher_keeps() -> None:
    """The terms on clickhouse-local over lower-cased text, the parameters bound by type:
    RE2, `regexpQuoteMeta` and `lowerUTF8` agree with the Python matcher on every case.
    Fails when the escaped needle or a bound is not valid RE2, or matches otherwise."""
    for needle in dict.fromkeys(case[0] for case in CASES):
        texts = [text for n, text, _ in CASES if n == needle]
        where, params = docset_sql(DocSetFilter(contains=needle, contains_whole=True))
        rows = clickhouse_local.run(
            [],
            "SELECT content FROM (SELECT text AS content, lowerUTF8(text) AS content_lc "
            "FROM (SELECT arrayJoin({texts:Array(String)}) AS text)) "
            f"WHERE {' AND '.join(where)}",
            {**params, "texts": texts},
        )
        kept = {row["content"] for row in rows}
        assert kept == {text for text in texts if _whole(needle, text)}, needle
        assert kept == {text for n, text, whole in CASES if n == needle and whole}, needle

"""The text rankings' term counts (`bm25.word_counts_sql`) against the lambda of
`countEqual(words, tok)` they replace, on clickhouse-local: the same UInt64 count for every
token, and the same BM25 score bit for bit over the production `loom.chunks`. The text and
postings rankings merge by score and a tie group is read by the score's bits, so a score one
bit off would reorder a page."""

from __future__ import annotations

import random

import pytest

from server.core import bm25
from server.knowledge.store import lexical, session_lexical
from tests.unit.clickhouse_local import CLICKHOUSE, ddl_less_vector_codec, run

pytestmark = pytest.mark.skipif(not CLICKHOUSE, reason="clickhouse binary not installed")

# The counts and the score as the rankings wrote them before: a lambda over the tokens.
_COUNT_EQUAL = bm25.tf_array_sql("countEqual(words, tok)", "{toks:Array(String)}")
_COUNT_EQUAL_SCORE = bm25.bm25_sum_sql(
    _COUNT_EQUAL, "{idfs:Array(Float32)}", dl="length(words)", avgdl="{avgdl:Float32}"
)
# Words of every class the split keeps: digits, `~`, a control byte, accents, and runs of
# scripts written without spaces, which a chunk stores as ICU's words.
_VOCABULARY = [f"w{i:03d}" for i in range(500)] + [
    "k8s",
    "~home",
    "a\x01b",
    "café",
    "naïve",
    "straße",
    "研究",
    "東京",
    "อากาศ",
]
_CJK = ["这项研究将在明年发表。", "東京で会議が開かれました", "วันนี้อากาศดีมาก"]


def _text(rng: random.Random, words: int) -> str:
    """Words drawn with a long tail, as text is, some upper-case, with separators."""
    weights = [1 / (rank + 1) for rank in range(len(_VOCABULARY))]
    drawn = rng.choices(_VOCABULARY, weights, k=words)
    drawn = [w.upper() if rng.random() < 0.1 else w for w in drawn]
    if rng.random() < 0.2:
        drawn.append(rng.choice(_CJK))
    return "".join(w + rng.choice((" ", ", ", ". ", "\n", "-", "(")) for w in drawn)


def test_the_counts_are_count_equal_s_for_every_token() -> None:
    """Fails when a token's count, or its type, differs from `countEqual(words, tok)`'s: a
    word held many times, a token held nowhere, an empty row, a token that is a prefix of a
    word. The session rankings' matched count is the tokens held, as `has(words, t)` counted
    them."""
    rng = random.Random(3)
    rows = [[], ["a"], ["ab", "abc", "ab", "abc", "abc"]]
    rows += [rng.choices(_VOCABULARY[:40], k=rng.randint(0, 300)) for _ in range(40)]
    toks = list(dict.fromkeys(["ab", "abc", "absent", *rng.sample(_VOCABULARY[:60], 50)]))
    got = run(
        [],
        f"""
        SELECT {bm25.word_counts_sql("words", "{toks:Array(String)}")} AS counts,
            {_COUNT_EQUAL} AS want, toTypeName(counts) = toTypeName(want) AS same_type,
            {session_lexical._MATCHED} AS matched,
            arraySum(t -> has(words, t), {{counted:Array(String)}}) AS want_matched
        FROM (SELECT arrayJoin({{rows:Array(Array(String))}}) AS words)
        """,
        {"rows": rows, "toks": toks, "counted": toks},
    )
    assert len(got) == len(rows)
    assert all(r["counts"] == r["want"] and r["same_type"] for r in got)
    assert all(int(r["matched"]) == int(r["want_matched"]) for r in got)
    assert any(c > 1 for r in got for c in r["counts"])


@pytest.mark.parametrize("size", [10, 100, 350])
def test_the_ranked_score_is_the_count_equal_score_bit_for_bit(size: int) -> None:
    """Fails when a candidate's score under `lexical.score_sql` differs by a bit from the
    one the `countEqual` lambda computed, over 300 chunks and a query of `size` tokens, some
    held by no chunk."""
    rng = random.Random(size)
    values = ", ".join(
        f"('o', 'n', 'doc{i}', 0, unhex('{_text(rng, rng.randint(20, 260)).encode().hex()}'), "
        f"unhex('{_text(rng, rng.randint(0, 6)).encode().hex()}'), 'm')"
        for i in range(300)
    )
    # The three commonest words, so nearly every chunk is a candidate, then the tail.
    toks = _VOCABULARY[:3] + rng.sample(_VOCABULARY[3:], size - 8)
    toks += [f"absent{i}" for i in range(5)]
    setup = [
        ddl_less_vector_codec("chunks"),
        "INSERT INTO loom.chunks (org, namespace, source_uri, chunk_idx, content, context, "
        f"embedding_model) VALUES {values}",
    ]
    [got] = run(
        setup,
        f"""
        WITH {lexical.WORDS} AS words
        SELECT count() AS candidates,
            countIf(reinterpretAsUInt64({lexical.score_sql()})
                != reinterpretAsUInt64({_COUNT_EQUAL_SCORE})) AS differ
        FROM loom.chunks
        WHERE {lexical.CANDIDATE} AND {lexical.HAS_TEXT}
        """,
        {
            "toks": toks,
            "idfs": [rng.uniform(0.05, 9.0) for _ in toks],
            "avgdl": rng.uniform(80.0, 200.0),
        },
    )
    assert int(got["candidates"]) > 250 and int(got["differ"]) == 0

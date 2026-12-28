"""The postings and term counts of content namespaces
(server/knowledge/domain/content_postings.py), their statistics cache
(server/knowledge/app/content_bm25.py) and the recount's steps
(server/knowledge/app/content_recount.py), with no ClickHouse: a fake shard client, and
clickhouse-local for the word split the cell's postings use and for the statistics read."""

from __future__ import annotations

import hashlib
import json
import math
import os
import random
import subprocess
import sys
from collections import Counter
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest
from clickhouse_connect.driver.exceptions import DatabaseError

from scripts.codegen import content_schema
from server.core import bm25, ch
from server.knowledge.app import bm25 as knowledge_bm25
from server.knowledge.app import content_bm25, content_recount
from server.knowledge.domain import content_postings as postings
from server.knowledge.domain import hidden_text
from server.knowledge.domain.chunk_terms import TERM_MAX_BYTES
from server.knowledge.domain.content_postings import Chunk, NamespaceStats, TermStats
from server.knowledge.domain.hidden_text import HELD, ChunkMark, HiddenSpan
from server.knowledge.store import content_postings as store
from server.workers import leader, pass_context
from tests.unit import clickhouse_local

KEY = bytes(range(16))
PINNED = {
    "alpha": 18192256670838884056,
    "loom": 12466606324647865310,
    "clickhouse": 14098724181149839794,
    "s3bucket": 14670289375969275275,
    "ünïcode": 3109619764552256920,
    "k8s": 1167087852018061995,
}
TEXTS = [
    ("Intro: Loom & ClickHouse", "Loom's s3bucket holds k8s logs; loom, LOOM, l00m!"),
    ("", "a an the ab abc ünïcode naïve—dash ~tilde~ x" + "y" * 200),
    ("ctx", "one,two;three\tfour\nfive (six) [seven] {eight} <nine> 10 100 1000"),
]


def _rows(chunks: list[Chunk], *, group_index: int = 0) -> list[postings.Posting]:
    return postings.postings(
        org_id=1, ns_id=2, doc_key=KEY, content_version=3, group_index=group_index, chunks=chunks
    )


def _terms(rows: list[postings.Posting]) -> list[postings.Posting]:
    return [r for r in rows if r.term != postings.CORPUS_TERM]


def test_term_ids_are_pinned_and_the_same_in_every_process() -> None:
    assert {w: postings.term_id(w) for w in PINNED} == PINNED
    code = (
        "from server.knowledge.domain.content_postings import term_id; "
        f"print([term_id(w) for w in {list(PINNED)!r}])"
    )
    env = {**os.environ, "PYTHONHASHSEED": "random"}
    out = subprocess.run(
        [sys.executable, "-c", code], capture_output=True, text=True, env=env, check=True
    )
    assert out.stdout.strip() == str(list(PINNED.values()))
    assert postings.CORPUS_TERM not in {postings.term_id(w) for w in PINNED}


@pytest.mark.skipif(clickhouse_local.CLICKHOUSE is None, reason="needs the clickhouse binary")
def test_terms_counts_and_lengths_are_the_cells_postings() -> None:
    """A chunk's terms, their counts and its length as `loom.chunk_terms_mv` splits them:
    words of `splitByNonAlpha` over `lowerUTF8` of context and text, a term 3 to 128 bytes.
    """
    for context, content in TEXTS:
        (cell,) = clickhouse_local.run(
            [],
            "WITH arrayConcat(splitByNonAlpha(lowerUTF8({context:String})), "
            "splitByNonAlpha(lowerUTF8({content:String}))) AS words "
            "SELECT length(words) AS doc_len, "
            "arrayFilter(w -> length(w) BETWEEN 3 AND 128, words) AS terms",
            {"context": context, "content": content},
        )
        rows = _rows([Chunk(0, content, context)])
        assert {r.chunk_length for r in rows} == {cell["doc_len"]}
        want = Counter(postings.term_id(t) for t in cell["terms"])
        assert {r.term: r.term_count for r in _terms(rows)} == dict(want)


def test_a_chunks_terms_are_the_cells_query_tokens() -> None:
    """The terms a chunk's postings hold are the tokens the cell's lexical leg asks for
    (`knowledge.app.bm25.tokenize`), so a query's term ids find them."""
    for context, content in TEXTS:
        tokens = knowledge_bm25.tokenize(f"{context} {content}")
        want = {postings.term_id(t) for t in tokens if len(t.encode()) <= TERM_MAX_BYTES}
        assert {r.term for r in _terms(_rows([Chunk(0, content, context)]))} == want
        assert content_bm25.query_terms(f"{context} {content}") == [
            postings.term_id(t) for t in tokens
        ]


def test_a_version_builds_the_same_rows_in_any_chunk_order() -> None:
    """A writer's batch, a restore and a move's rebuild read a version's chunks in their
    own orders and build the same rows."""
    chunks = [Chunk(i, f"{context} {content}") for i, (context, content) in enumerate(TEXTS)]
    assert sorted(_rows(chunks)) == sorted(_rows(chunks[::-1]))


def test_a_chunk_with_a_held_value_or_no_text_has_no_postings() -> None:
    held = ChunkMark(HELD, "ab" * 32, 1)
    assert _rows([Chunk(0, "alpha beta", mark=held), Chunk(1, "", "context words")]) == []


def test_each_chunk_with_a_term_has_one_corpus_posting_with_its_length() -> None:
    rows = _rows([Chunk(0, "alpha beta alpha"), Chunk(1, "a b c"), Chunk(2, "gamma", "ctx")])
    corpus = [r for r in rows if r.term == postings.CORPUS_TERM]
    assert [(r.chunk, r.level, r.term_count, r.chunk_length) for r in corpus] == [
        (0, 0, 0, 3),
        (2, 0, 0, 2),
    ]


def test_a_posting_carries_its_versions_group_and_its_chunks_hidden_mark() -> None:
    mark = ChunkMark("screen", "0123456789abcdef" * 4, 1)
    rows = _rows([Chunk(0, "alpha beta"), Chunk(1, "gamma", mark=mark)], group_index=9)
    assert {r.group_index for r in rows} == {9}
    assert {(r.chunk, r.hidden, r.hidden_passage) for r in rows} == {
        (0, 0, 0),
        (1, 1, 0x0123456789ABCDEF),
    }
    # The row is the table's columns, no identity tuple and no insert time, and names its
    # document by the first 8 bytes of the version's key.
    assert postings.Posting._fields == (
        *("org_id", "ns_id", "term", "level", "doc_key8", "content_version", "chunk"),
        *("term_count", "chunk_length", "group_index", "hidden", "hidden_passage"),
    )
    assert {r.doc_key8 for r in rows} == {0x0001020304050607}


def test_a_postings_hidden_mark_is_the_cells_chunk_mark_with_no_passage_shown() -> None:
    passage = "0123456789abcdef" * 4
    span = HiddenSpan(passage, "vanish", "body", 10, 20)
    text = "visible words here and then some"
    marks = hidden_text.chunk_marks([(0, 9), (9, 25)], [span])
    rows = _rows([Chunk(i, text, mark=m) for i, m in enumerate(marks)])
    assert {(r.chunk, r.hidden, r.hidden_passage) for r in rows} == {
        (0, marks[0].hidden, 0),
        (1, marks[1].hidden, postings.passage_id(passage)),
    }
    assert marks[1].hidden == 1
    # A passage a person shows later is a head change: the rows stay as written.
    shown = hidden_text.chunk_marks([(0, 9), (9, 25)], [span], visible={passage})
    assert shown[1].hidden == 0


def test_a_postings_level_comes_from_its_own_chunk_alone() -> None:
    assert [postings.level(tf, n) for tf, n in [(1, 200), (1, 50), (5, 50), (1, 1000)]] == [
        558,
        352,
        97,
        847,
    ]
    # 10 bits: the heaviest weight is level 0 and the lightest 1,023, and the counts and
    # lengths of ordinary chunks reach every level between, none skipped.
    assert postings.LEVELS == 1024
    assert postings.level(60000, 3) == 0 and postings.level(1, 10**7) == postings.LEVELS - 1
    grid = {postings.level(tf, n) for tf in range(1, 200) for n in range(1, 5000, 7)}
    assert grid == set(range(1, 981))
    # More of the term weighs more, a longer chunk less: ascending level is heaviest first.
    assert postings.level(4, 200) < postings.level(2, 200) < postings.level(1, 200)
    assert postings.level(2, 100) < postings.level(2, 400)
    weights = sorted(
        ((tf, n) for tf in range(1, 30) for n in range(10, 400, 13)),
        key=lambda x: -postings.weight(*x),
    )
    levels = [postings.level(tf, n) for tf, n in weights]
    assert levels == sorted(levels)
    # Another chunk of the version changes no posting of this one.
    alone = _rows([Chunk(0, "alpha alpha beta")])
    beside = _rows([Chunk(0, "alpha alpha beta"), Chunk(1, " ".join(["gamma"] * 500))])
    assert [r for r in beside if r.chunk == 0] == alone


def _counts(rows: list[postings.TermCount]) -> dict[tuple[int, int], tuple[int, int]]:
    return {(r.term, r.level): (r.chunks, r.postings) for r in rows}


def test_term_counts_count_the_visible_chunks_that_hold_a_term() -> None:
    hidden = ChunkMark("screen", "ab" * 32, 1)
    rows = _rows(
        [
            Chunk(0, "alpha beta"),
            Chunk(1, "alpha gamma"),
            Chunk(2, "beta"),
            Chunk(3, "alpha", mark=hidden),
        ]
    )
    found = postings.term_counts(rows, chunk_sign=1, posting_sign=1)
    by_term: dict[int, list[int]] = {}
    for r in found:
        by_term.setdefault(r.term, [0, 0])
        by_term[r.term][0] += r.chunks
        by_term[r.term][1] += r.postings
    alpha = postings.term_id("alpha")
    assert by_term[alpha] == [2, 3]  # three chunks hold it, one of them hidden
    assert by_term[postings.term_id("beta")] == [2, 2]
    # The corpus row: the three visible chunks and their summed length.
    assert by_term[postings.CORPUS_TERM] == [3, 2 + 2 + 1]


def test_what_counts_and_what_only_sizes_the_read() -> None:
    rows = _rows([Chunk(0, "alpha beta"), Chunk(1, "alpha")])
    new = _counts(postings.term_counts(rows, chunk_sign=1, posting_sign=1))
    # An access-listed, labelled or mirrored document: posting counts alone, no corpus row.
    unseen = _counts(postings.term_counts(rows, chunk_sign=0, posting_sign=1))
    assert {k: (0, p) for k, (_, p) in new.items() if k[0] != postings.CORPUS_TERM} == unseen
    # An ended version takes back what it added.
    ended = _counts(postings.term_counts(rows, chunk_sign=-1, posting_sign=-1))
    assert ended == {k: (-c, -p) for k, (c, p) in new.items()}
    # Narrowed to an access list: its chunks leave the counts, its postings stay. The corpus
    # row moves with the chunks: its postings column holds their length.
    narrowed = _counts(postings.term_counts(rows, chunk_sign=-1, posting_sign=0))
    corpus = (postings.CORPUS_TERM, 0)
    assert narrowed == {k: (-c, -p if k == corpus else 0) for k, (c, p) in new.items()}
    # A head row that shows a hidden passage changes nothing.
    assert postings.term_counts(rows, chunk_sign=0, posting_sign=0) == []


def test_the_delta_token_names_the_namespace_the_version_and_the_change() -> None:
    tokens = {
        postings.dedup_token(1, 2, KEY, 3, "add@1"),
        postings.dedup_token(1, 5, KEY, 3, "add@1"),
        postings.dedup_token(4, 2, KEY, 3, "add@1"),
        postings.dedup_token(1, 2, KEY, 4, "add@1"),
        postings.dedup_token(1, 2, KEY, 3, "end@2"),
    }
    assert len(tokens) == 5
    assert postings.dedup_token(1, 2, KEY, 3, "add@1") in tokens


def _crossings(levels: dict[int, int]) -> list[tuple[int, int, int]]:
    """`TermStats.crossings` of a term's postings by level, as `store.STATS_SQL` keeps them:
    each level, best first, where the running count reaches a power of two, and the last."""
    held = sorted((lv, n) for lv, n in levels.items() if n > 0)
    out: list[tuple[int, int, int]] = []
    running = 0
    for i, (lv, n) in enumerate(held):
        if (running + n).bit_length() > running.bit_length() or i == len(held) - 1:
            out.append((lv, running, n))
        running += n
    return out


def _term_df_ddl() -> str:
    """`term_df` as the content migrations leave it, less its settings, which hold the
    migration runner's placeholder."""
    return content_schema.tables()["term_df"].render().split("\nSETTINGS ")[0]


@pytest.mark.skipif(clickhouse_local.CLICKHOUSE is None, reason="needs the clickhouse binary")
def test_the_statistics_read_sums_each_term_and_returns_its_crossings_alone() -> None:
    a, b, c = postings.term_id("alpha"), postings.term_id("beta"), postings.term_id("gamma")
    rng = random.Random(7)
    # A common term in most of its levels, as a writer's deltas and later ones in another
    # part: a level that gains, and after its last level one that an ended version takes to
    # 0 and one stale below it.
    common = {lv: rng.randint(1, 9) for lv in range(980) if rng.random() < 0.65}
    first = min(common)
    rows = [(1, a, lv, 1, n) for lv, n in common.items()]
    rows += [(1, a, 990, 1, 2), (1, 0, 0, 10, 2000)]
    later = [(1, a, first, 0, 5), (1, a, 990, -1, -2), (1, a, 991, 0, -3), (1, 0, 0, -1, -150)]
    common[first] += 5
    # A rare term, one whose postings all ended, and a namespace with no corpus row.
    rows += [(1, b, 40, 2, 3), (1, c, 9, 1, 1), (2, a, 2, 6, 6)]
    later += [(1, c, 9, -1, -1)]

    def insert(org_id: int, values: list[tuple[int, ...]]) -> str:
        return "INSERT INTO term_df (org_id, ns_id, term, level, chunks, postings) VALUES " + (
            ", ".join(str((org_id, *v)) for v in values)
        )

    # Another org's rows on the same shard.
    found = clickhouse_local.run(
        [_term_df_ddl(), insert(5, rows), insert(5, later), insert(6, rows)],
        store.STATS_SQL,
        {"org_id": 5, "ns_ids": [1, 2, 3], "terms": [0, a, b, c]},
    )
    stats = postings.namespace_stats(found)
    assert len(found) == 5 and set(stats) == {1, 2}
    assert (stats[1].chunks, stats[1].length) == (9, 1850)
    held = stats[1].terms[a]
    assert held.chunks == len(common)
    assert list(held.crossings) == _crossings(common)
    # Hundreds of levels hold postings; about a dozen are kept.
    assert len(common) > 500 and len(held.crossings) <= sum(common.values()).bit_length() + 1
    assert stats[1].terms[b] == TermStats(2, ((40, 0, 3),))
    assert stats[1].terms[c] == TermStats(0, ())
    assert (stats[2].chunks, stats[2].length) == (0, 0)
    assert stats[2].terms == {a: TermStats(6, ((2, 0, 6),))}
    summed = postings.summed(stats.values(), [a, b])
    assert (summed.n, summed.avgdl) == (9, 1850 / 9)
    assert summed.idfs == {a: bm25.idf(held.chunks + 6, 9), b: bm25.idf(2, 9)}


def _read(levels: dict[int, int], r: postings.TermRange) -> float:
    """The postings `r` reads of a term whose postings by level are `levels`."""
    above = sum(n for lv, n in levels.items() if lv < r.last_level)
    at = levels.get(r.last_level, 0)
    return above + (at if r.cutoff is None else at * r.cutoff / (1 << 64))


def test_a_term_range_reads_down_to_the_level_that_reaches_the_read() -> None:
    crossings = ((0, 0, 10), (40, 10, 50), (1023, 60, 100))
    r = postings.term_range(1, 7, crossings, 30)
    assert r is not None and r.last_level == 40
    # The 20 left of the read, a quarter more, of the level's 50: half the posting keys.
    assert r.cutoff == 1 << 63
    whole = postings.term_range(1, 7, crossings, 1000)
    assert whole is not None and (whole.last_level, whole.cutoff) == (1023, None)
    # A cut-off past the level's keys reads all of it.
    full = postings.term_range(1, 7, crossings, 55)
    assert full is not None and (full.last_level, full.cutoff) == (40, None)
    assert postings.term_range(1, 7, (), 30) is None
    # A cut-off is a posting key, never past the last one.
    tiny = postings.term_range(1, 7, ((0, 0, 1 << 62),), 1)
    assert tiny is not None and tiny.cutoff is not None and 0 < tiny.cutoff < 1 << 64
    # Levels 0 to 7 hold one posting each, and 0, 1, 3 and 7 are kept: a read of 6 ends in
    # level 5, not kept, so the range reads the 7 postings above level 7.
    ones = dict.fromkeys(range(8), 1)
    assert _crossings(ones) == [(0, 0, 1), (1, 1, 1), (3, 3, 1), (7, 7, 1)]
    assert postings.term_range(1, 7, _crossings(ones), 6) == postings.TermRange(1, 7, 6, None)


def test_a_term_range_reads_at_least_its_read_and_fewer_than_twice() -> None:
    rng = random.Random(3)
    for _ in range(300):
        levels = {lv: rng.choice([1, 1, 2, 5, 40, 900]) for lv in rng.sample(range(1024), 300)}
        total = sum(levels.values())
        for read in (1, 2, 3, 1000, 1024, 1500, 3000, 8192, 10_000, total, total + 1):
            r = postings.term_range(1, 7, _crossings(levels), read)
            assert r is not None
            got = _read(levels, r)
            if total <= read:
                assert (r.last_level, r.cutoff, got) == (max(levels), None, total)
            else:
                assert read <= got < 2 * read, (read, got)


def test_a_narrow_reader_widens_its_read() -> None:
    def widen(share: float | None) -> float:
        return postings.widening(share, below=0.3, most=8.0)

    assert [widen(s) for s in (1.0, 0.3, 0.1, 0.0375, 0.03, 0.0, None)] == pytest.approx(
        [1.0, 1.0, 3.0, 8.0, 8.0, 8.0, 8.0]
    )
    t = postings.term_id("alpha")
    stats = {1: NamespaceStats(100, 1000, {t: TermStats(5, ((0, 0, 10_000),))})}
    (one,) = postings.ranges(stats, [t], {1: 1.0}, per_term=1000, widen_below=0.3, widen_max=8)
    (three,) = postings.ranges(stats, [t], {1: 0.1}, per_term=1000, widen_below=0.3, widen_max=8)
    assert one.cutoff is not None and three.cutoff is not None
    assert three.cutoff / one.cutoff == pytest.approx(3.0, rel=1e-6)
    # A term the namespace does not hold reads nothing.
    assert postings.ranges(stats, [t + 1], {}, per_term=10, widen_below=0.3, widen_max=8) == []


# Document keys as the shards hold them, the bounds of the key space among them.
_DOC_KEYS = [hashlib.sha256(str(i).encode()).digest()[:16] for i in range(400)] + [
    bytes(16),
    b"\xff" * 16,
    bytes(7) + b"\x01" + b"\xff" * 8,
    bytes(7) + b"\x02" + bytes(8),
]


def test_a_posting_key_orders_as_the_first_8_bytes_of_the_document_key() -> None:
    keys = _DOC_KEYS
    assert sorted(keys, key=postings.doc_key8) == sorted(keys, key=lambda k: k[:8])
    for a, b in zip(keys, keys[1:], strict=False):
        assert (postings.doc_key8(a) < postings.doc_key8(b)) == (a[:8] < b[:8])
    assert postings.doc_key8(bytes(16)) == 0 and postings.doc_key8(b"\xff" * 16) == (1 << 64) - 1
    # A table keyed by the full key reads a posting's document as the keys that start with
    # its 8 bytes, and a slice of posting keys as the full keys between its ends' ranges.
    for k in keys:
        first, last = postings.full_keys(postings.doc_key8(k))
        assert first <= k <= last and first[:8] == last[:8] == k[:8]
    slices = postings.key_slices(5)
    for k in keys:
        held = [
            i
            for i, (lo, hi) in enumerate(slices)
            if postings.full_keys(lo)[0] <= k <= postings.full_keys(hi)[1]
        ]
        assert held == [i for i, (lo, hi) in enumerate(slices) if lo <= postings.doc_key8(k) <= hi]
        assert len(held) == 1


@pytest.mark.skipif(clickhouse_local.CLICKHOUSE is None, reason="needs the clickhouse binary")
def test_the_shards_posting_key_of_a_document_key_is_the_builders() -> None:
    """The statements join postings to heads by `store.DOC_KEY8` over the heads' 16-byte key:
    the key `content_postings.doc_key8` writes."""
    expression = store.DOC_KEY8.format("toFixedString(unhex(k), 16)")
    (row,) = clickhouse_local.run(
        [],
        f"SELECT arrayMap(k -> {expression}, {{keys:Array(String)}}) AS found",
        {"keys": [k.hex() for k in _DOC_KEYS]},
    )
    assert [int(v) for v in row["found"]] == [postings.doc_key8(k) for k in _DOC_KEYS]


def test_one_row_a_chunk_version() -> None:
    hit = postings.Hit(1, postings.doc_key8(KEY), 3, 0, 4, 0, 0, 2.5)
    other = hit._replace(chunk=1)
    assert postings.one_per_chunk([hit, hit._replace(group_index=5), other]) == [hit, other]


def test_the_leg_statement_reads_one_range_a_term_and_only_readable_groups() -> None:
    ranges = [
        postings.TermRange(1, 7, 3, 1 << 63),
        postings.TermRange(2, 7, 1015, None),
    ]
    readable = store.readable_groups({1: [0, 4], 2: [1]})
    sql, params = store.leg_sql(9, ranges, {7: 1.5}, 200.0, readable, 200)
    assert sql.count("term = {t0:UInt64}") == 1 and sql.count("term = {t1:UInt64}") == 1
    assert "level = {l0:UInt16} AND doc_key8 <= {k0:UInt64}" in sql
    assert "level <= {l1:UInt16}" in sql
    assert (params["l0"], params["k0"], params["l1"]) == (3, 1 << 63, 1015)
    assert "k1" not in params
    assert (params["rn0"], params["rg0"], params["rn1"], params["rg1"]) == (1, [0, 4], 2, [1])
    assert store.readable_groups({}) == ("0", {})


def test_the_leg_reads_its_settings_when_it_runs(monkeypatch: pytest.MonkeyPatch) -> None:
    t = postings.term_id("alpha")
    stats = {1: NamespaceStats(100, 1000, {t: TermStats(5, ((0, 0, 10_000),))})}
    s = content_bm25.settings
    monkeypatch.setattr(s, "knowledge_content_lexical_postings_per_term", 1000)
    monkeypatch.setattr(s, "knowledge_content_lexical_widen_below_share", 0.3)
    monkeypatch.setattr(s, "knowledge_content_lexical_widen_max", 8.0)

    def cutoff(share: float) -> int:
        (r,) = content_bm25.leg_ranges(stats, [t], {1: share})
        assert r.cutoff is not None
        return r.cutoff

    full = cutoff(1.0)
    assert cutoff(0.1) / full == pytest.approx(3.0, rel=1e-6)
    monkeypatch.setattr(s, "knowledge_content_lexical_widen_max", 2.0)
    assert cutoff(0.1) / full == pytest.approx(2.0, rel=1e-6)
    monkeypatch.setattr(s, "knowledge_content_lexical_widen_below_share", 0.1)
    assert cutoff(0.1) == full
    monkeypatch.setattr(s, "knowledge_content_lexical_postings_per_term", 500)
    assert cutoff(1.0) / full == pytest.approx(0.5, rel=1e-6)
    monkeypatch.setattr(s, "knowledge_content_lexical_candidates", 50)
    ranges = content_bm25.leg_ranges(stats, [t], {1: 1.0})
    readable = store.readable_groups({1: [0]})
    _, params = content_bm25.leg_statement(
        9, ranges, postings.summed(stats.values(), [t]), readable
    )
    assert params["keep"] == 50


def test_the_recount_runs_on_its_interval_within_its_own_deadline(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.workers import registry

    s = registry.settings
    monkeypatch.setattr(s, "knowledge_content_recount_interval_seconds", 600)
    monkeypatch.setattr(s, "knowledge_content_recount_behind_interval_seconds", 120)
    monkeypatch.setattr(s, "knowledge_content_recount_pass_seconds", 900)
    spec = registry.worker_spec("content_recount")
    assert spec.interval_seconds == 600 and spec.first_pass_due is not None
    assert spec.behind_interval_seconds == 120
    # The shortest pass still leaves the longest settle wait (600 s) room to read and write.
    assert spec.deadline_seconds() == 900


def test_a_recount_steps_through_even_term_ranges_with_its_heavy_terms_in_slices() -> None:
    w = -(-(1 << 64) // 5)
    steps = postings.recount_steps(450, {}, 100, 0, postings.LAST_TERM)
    assert [(s.lo, s.hi, s.heavy) for s in steps] == [
        (i * w, min((i + 1) * w, 1 << 64) - 1, ()) for i in range(5)
    ]
    # A sweep resumed inside a range starts with the rest of it.
    resumed = postings.recount_steps(450, {}, 100, 3 * w + 5, postings.LAST_TERM)
    assert resumed[0] == (3 * w + 5, 4 * w - 1, ())
    # A walk through a held range reads that range alone.
    assert postings.recount_steps(450, {}, 100, w, 2 * w - 1) == [(w, 2 * w - 1, ())]
    # Heavy terms leave the ranges' count and join the step that holds them, in slices.
    t = 2 * w + 7
    steps = postings.recount_steps(
        450, {postings.CORPUS_TERM: 250, t: 150}, 100, 0, postings.LAST_TERM
    )
    third = -(-(1 << 64) // 3)
    assert [(s.lo, s.heavy) for s in steps] == [(0, ((0, 3),)), (third, ((t, 2),)), (2 * third, ())]
    # The slices cover the posting keys, each next to the one before.
    slices = postings.key_slices(3)
    assert slices[0][0] == 0 and slices[-1][1] == (1 << 64) - 1
    ends = [k for pair in slices for k in pair]
    assert all(ends[i] + 1 == ends[i + 1] for i in range(1, len(ends) - 1, 2))


class FakeShard:
    """A content shard client that answers `term_df` reads from rows and records what is
    sent."""

    def __init__(self, rows: list[dict[str, Any]] | None = None) -> None:
        self.rows = rows or []
        self.reads: list[dict[str, Any]] = []
        self.inserts: list[tuple[str, list[dict[str, Any]], dict[str, Any] | None]] = []

    async def query_all(self, sql: str, params: dict[str, Any] | None = None) -> list[Any]:
        self.reads.append(dict(params or {}))
        p = params or {}
        return [
            r
            for r in self.rows
            if r["ns_id"] in p.get("ns_ids", ()) and r["term"] in p.get("terms", ())
        ]

    async def insert(
        self, table: str, rows: list[dict[str, Any]], settings: dict[str, Any] | None = None
    ) -> None:
        self.inserts.append((table, rows, settings))


def _row(ns_id: int, term: int, chunks: int, postings: int) -> dict[str, Any]:
    """A row of `store.STATS_SQL`: a term whose postings are all in level 2."""
    return {
        "ns_id": ns_id,
        "term": term,
        "chunks": chunks,
        "postings": postings,
        "crossings": [(2, 0, postings)],
    }


async def test_statistics_read_once_per_shard_cold_and_not_warm() -> None:
    content_bm25.reset_cache()
    a = postings.term_id("alpha")
    c = FakeShard([_row(1, 0, 4, 40), _row(1, a, 2, 3), _row(2, 0, 6, 60)])
    cold = await content_bm25.namespace_stats(c, shard=1, org_id=5, ns_ids=[1, 2, 3], terms=[a])
    assert len(c.reads) == 1
    assert (cold[1].chunks, cold[1].terms[a].chunks, cold[2].terms) == (4, 2, {})
    assert (cold[3].chunks, cold[3].length, cold[3].terms) == (0, 0, {})
    warm = await content_bm25.namespace_stats(c, shard=1, org_id=5, ns_ids=[1, 2], terms=[a])
    assert len(c.reads) == 1 and warm == {1: cold[1], 2: cold[2]}
    # A namespace that holds nothing and a term a namespace lacks are cached as empty; a
    # new term is read for its own.
    assert warm[2].terms == {}
    await content_bm25.namespace_stats(c, shard=1, org_id=5, ns_ids=[2, 3], terms=[a])
    assert len(c.reads) == 1
    b = postings.term_id("beta")
    await content_bm25.namespace_stats(c, shard=1, org_id=5, ns_ids=[1], terms=[a, b])
    assert c.reads[-1]["terms"] == [postings.CORPUS_TERM, b]


async def test_statistics_are_not_served_past_their_ttl(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    a = postings.term_id("alpha")
    c = FakeShard([_row(1, a, 2, 3)])
    content_bm25.reset_cache()
    now = [1_000.0]
    monkeypatch.setattr(content_bm25, "time", SimpleNamespace(time=lambda: now[0]))
    monkeypatch.setattr(content_bm25.settings, "knowledge_bm25_corpus_ttl_s", 60.0)
    await content_bm25.namespace_stats(c, shard=1, org_id=6, ns_ids=[1], terms=[a])
    now[0] += 59
    await content_bm25.namespace_stats(c, shard=1, org_id=6, ns_ids=[1], terms=[a])
    assert len(c.reads) == 1
    now[0] += 1
    await content_bm25.namespace_stats(c, shard=1, org_id=6, ns_ids=[1], terms=[a])
    assert len(c.reads) == 2
    # The setting is live: lowered, it ends an entry read under the old one.
    monkeypatch.setattr(content_bm25.settings, "knowledge_bm25_corpus_ttl_s", 0.5)
    now[0] += 1
    await content_bm25.namespace_stats(c, shard=1, org_id=6, ns_ids=[1], terms=[a])
    assert len(c.reads) == 3


async def test_the_term_cache_is_bounded_by_the_levels_it_keeps(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    content_bm25.reset_cache()
    a = postings.term_id("alpha")
    three = [(0, 0, 1), (1, 1, 2), (2, 3, 4)]
    c = FakeShard([{**_row(ns, a, 1, 7), "crossings": three} for ns in (1, 2, 3, 4)])
    monkeypatch.setattr(content_bm25._TERMS, "maxweight", 10)
    cold = await content_bm25.namespace_stats(c, shard=1, org_id=5, ns_ids=[1, 2, 3, 4], terms=[a])
    assert {ns: s.terms[a].crossings for ns, s in cold.items()} == dict.fromkeys(
        (1, 2, 3, 4), tuple(three)
    )
    # Each entry weighs its three levels and one: two fit, the namespaces read last.
    assert (len(content_bm25._TERMS), content_bm25._TERMS.weight) == (2, 8)
    await content_bm25.namespace_stats(c, shard=1, org_id=5, ns_ids=[3, 4], terms=[a])
    assert len(c.reads) == 1
    await content_bm25.namespace_stats(c, shard=1, org_id=5, ns_ids=[1], terms=[a])
    assert len(c.reads) == 2 and c.reads[-1]["ns_ids"] == [1]
    content_bm25.reset_cache()


# A mark's insert time as the driver reads a DateTime64: a naive UTC wall time.
_AT = datetime(2026, 1, 2, 3, 4, 5, 123_000)
_AT_MS = (_AT.replace(tzinfo=UTC) - datetime(1970, 1, 1, tzinfo=UTC)) // timedelta(milliseconds=1)


def _mark(ns_id: int = 2, org_id: int = 1) -> store.Mark:
    return store.Mark(org_id, ns_id, "acme", f"docs-{ns_id}", _AT, 90)


class Recount:
    """The recount's statements on fake shards: each namespace's marks, placement and plan,
    the corrections each read of a term range returns in turn, the keys documents written
    meanwhile hold at each check (none: no head written), and what the pass writes. A write
    runs its block's attempt check first, as the client does before each attempt; `stale`
    makes the workers lease stale."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, *marks: store.Mark) -> None:
        self.marked = {1: list(marks)}
        self.state = {m.ns_id: "active" for m in marks}
        self.postings = {m.ns_id: 0 for m in marks}
        self.heavy: dict[int, dict[int, int]] = {m.ns_id: {} for m in marks}
        # (ns_id, lo) -> the corrections of each read, the last one repeated
        self.reads: dict[tuple[int, int], list[dict[tuple[int, int], tuple[int, int]]]] = {}
        # ns_id -> the keys written documents hold at each check, the last one repeated
        self.written: dict[int, list[set[tuple[int, int]]]] = {}
        self.checked: set[tuple[int, int]] = set()
        self.failing: set[int] = set()
        self.sent: list[tuple[Any, ...]] = []
        # The time each check asks for writes since, in the shard's epoch milliseconds.
        self.since: list[int] = []
        # The max_execution_time each range read is sent with.
        self.deadlines: list[Any] = []
        self.now = 0.0
        self.stale = False
        monkeypatch.setattr(
            leader, "current", lambda: SimpleNamespace(fresh=lambda: False) if self.stale else None
        )
        for name in (
            "marks",
            "now_ms",
            "plan",
            "recount",
            "term_slice",
            "heavy_term_df",
            "written_since",
            "touched",
            "insert_term_counts",
            "clear_mark",
        ):
            monkeypatch.setattr(store, name, getattr(self, name))
        monkeypatch.setattr(content_recount.content_placement, "rows", self.rows)
        monkeypatch.setattr(content_recount.content_directory, "writer_client", self.client)
        monkeypatch.setattr(content_recount.org_registry, "work_refused", self.refused)
        monkeypatch.setattr(content_recount.org_registry, "takes_work", lambda org, r: True)
        # The fake clock is the pass's too, so its time left runs down with the reads.
        monkeypatch.setattr(content_recount, "time", SimpleNamespace(monotonic=self.clock))
        monkeypatch.setattr(pass_context, "time", SimpleNamespace(monotonic=self.clock))
        monkeypatch.setattr(content_recount.asyncio, "sleep", self.sleep)
        monkeypatch.setattr(content_recount.settings, "knowledge_content_recount_settle_s", 5.0)
        monkeypatch.setattr(
            content_recount.settings, "knowledge_content_recount_range_postings", 100
        )

    def clock(self) -> float:
        return self.now

    async def sleep(self, seconds: float) -> None:
        self.now += seconds

    async def client(self, shard: int) -> int:
        return shard

    async def refused(self) -> list[str]:
        return []

    async def rows(self, c: int, org_id: int, ns_ids: list[int]) -> dict[int, Any]:
        return {n: SimpleNamespace(state=self.state[n], generation=3) for n in ns_ids}

    async def marks(self, c: int) -> list[store.Mark]:
        return self.marked[c]

    async def now_ms(self, c: int) -> int:
        """The shard's clock runs 1,000 s ahead of the fake one, in milliseconds."""
        return round((1_000 + self.now) * 1000)

    async def plan(self, c: int, org_id: int, ns_id: int, span: int) -> store.Plan:
        return store.Plan(self.postings[ns_id], dict(self.heavy[ns_id]))

    async def recount(
        self, c: int, org_id: int, ns_id: int, lo: int, hi: int, heavy: list[int]
    ) -> list[postings.TermCount]:
        """A read takes a second of the fake clock."""
        sent = ch.ContentShardClient("member", 8443, "shard_1")._statement_settings(
            store.RECOUNT_SQL, store.RECOUNT_SETTINGS, "read"
        )
        self.deadlines.append(sent["max_execution_time"])
        self.now += 1.0
        self.sent.append(("read", ns_id, lo))
        if ns_id in self.failing:
            raise RuntimeError("MEMORY_LIMIT_EXCEEDED")
        found = self.reads.get((ns_id, lo), [{}])
        answer = found.pop(0) if len(found) > 1 else found[0]
        return [postings.TermCount(org_id, ns_id, t, b, *v) for (t, b), v in answer.items()]

    async def term_slice(
        self, c: int, org_id: int, ns_id: int, term: int, first: int, last: int
    ) -> store.Counts:
        self.sent.append(("slice", ns_id, term, first, last))
        return {0: (1, 10)}

    async def heavy_term_df(self, c: int, org_id: int, ns_id: int, term: int) -> store.Counts:
        return {0: (2, 20), 1: (0, 4)}

    async def written_since(self, c: int, org_id: int, ns_id: int, since_ms: int) -> bool:
        """Each check starts here: it takes the next of the namespace's written keys."""
        self.since.append(since_ms)
        found = self.written.get(ns_id, [set()])
        self.checked = found.pop(0) if len(found) > 1 else found[0]
        return bool(self.checked)

    async def touched(
        self, c: int, org_id: int, ns_id: int, keys: list[tuple[int, int]], since_ms: int
    ) -> set[tuple[int, int]]:
        self.sent.append(("touched", ns_id, sorted(keys)))
        return self.checked & set(keys)

    async def insert_term_counts(self, c: int, rows: list[postings.TermCount], token: str) -> None:
        ch._check_attempt()
        self.sent.append(("insert", rows[0].ns_id, sorted((r.term, r.chunks) for r in rows)))

    async def clear_mark(self, c: int, mark: store.Mark) -> None:
        ch._check_attempt()
        self.sent.append(("clear", mark.ns_id))


async def _pass(
    cursor: str = "", time_left: float = math.inf
) -> tuple[content_recount.Result, pass_context.PassContext]:
    ctx = pass_context.begin("content_recount", resume_cursor=cursor)
    ctx.deadline_at = None if time_left == math.inf else pass_context.time.monotonic() + time_left
    try:
        return await content_recount.recount([1]), ctx
    finally:
        pass_context.clear()


def _sent(fake: Recount, what: str) -> list[tuple[Any, ...]]:
    return [s[1:] for s in fake.sent if s[0] == what]


async def test_the_recount_writes_what_no_write_touched_then_clears_the_mark(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A batch between its count insert and its head insert at a read makes its keys read
    wrong; its head lands before the check, so the pass holds back the keys its document
    holds, writes the rest, and keeps the mark until a sweep that holds nothing back."""
    fake = Recount(monkeypatch, _mark())
    drift, in_flight = {(7, 0): (-1, -1)}, {(8, 2): (1, 1)}
    fake.reads[2, 0] = [drift | in_flight, {}]
    fake.written[2] = [{(8, 2)}, set()]
    result, ctx = await _pass()
    assert fake.sent == [
        ("read", 2, 0),
        ("touched", 2, [(7, 0), (8, 2)]),
        ("insert", 2, [(7, -1)]),
    ]
    assert (result.corrections, result.held, result.held_steps, result.recounted) == (1, 1, 1, 0)
    assert result.oldest_mark_s == 90 and not ctx.behind
    # The walk ended having held its one step, the whole term space: the next walk reads
    # it again, and the cursor keeps the sweep's mark alone.
    assert json.loads(ctx.cursor) == {"after": [1, 1, 2], "sweeps": [[1, 1, 2, _AT_MS]]}
    fake.sent.clear()
    result, ctx = await _pass(ctx.cursor)
    assert fake.sent == [("read", 2, 0), ("clear", 2)]
    assert (result.recounted, result.oldest_mark_s, ctx.behind) == (1, 0, False)


async def test_a_step_is_checked_the_settle_time_after_its_reads(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = Recount(monkeypatch, _mark(2), _mark(3))
    fake.reads[2, 0] = fake.reads[3, 0] = [{(7, 0): (-1, -1)}]
    waited: list[float] = []

    async def sleep(seconds: float) -> None:
        waited.append(seconds)
        fake.now += seconds

    monkeypatch.setattr(content_recount.asyncio, "sleep", sleep)
    await _pass()
    # The reads end at 1 and 2; each check runs 5 after its read ended, and holds back the
    # keys of documents with a head row since the settle time before its read began.
    assert waited == [4.0, 1.0] and fake.now == 7.0
    assert fake.since == [995_000, 996_000]
    assert [s[0] for s in fake.sent].count("insert") == 2


async def test_corrections_are_inserted_before_the_mark_is_cleared(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = Recount(monkeypatch, _mark())
    fake.reads[2, 0] = [{(7, 0): (-1, -1), (0, 0): (-1, -5)}]
    result, _ = await _pass()
    assert fake.sent[-2:] == [("insert", 2, [(0, -1), (7, -1)]), ("clear", 2)]
    assert (result.corrections, result.recounted) == (2, 1)


@pytest.mark.parametrize("ranges", [1, 10])
async def test_a_runner_whose_lease_goes_stale_during_a_check_inserts_no_correction(
    monkeypatch: pytest.MonkeyPatch, ranges: int
) -> None:
    """The workers lease goes stale while a step's check reads, after the pass's last stop
    check: the next runner reads the same drift, so the stale one sends no correction and
    no clear, and its pass ends. A one-range namespace's step is checked after the reads;
    a ten-range one's first step is checked between the sixth and seventh reads. The next
    pass reads the step again and corrects it once."""
    fake = Recount(monkeypatch, _mark())
    fake.postings[2] = ranges * 100
    fake.reads[2, 0] = [{(7, 0): (-1, -1)}]
    written_since = fake.written_since

    async def stale_during_the_check(*args: Any) -> bool:
        fake.stale = True
        return await written_since(*args)

    monkeypatch.setattr(store, "written_since", stale_during_the_check)
    with pytest.raises(pass_context.PassStopped):
        await _pass()
    assert len(_sent(fake, "read")) == min(ranges, 6)
    assert _sent(fake, "insert") == _sent(fake, "clear") == []
    fake.stale = False
    monkeypatch.setattr(store, "written_since", written_since)
    fake.sent.clear()
    result, _ = await _pass()
    assert _sent(fake, "insert") == [(2, [(7, -1)])] and fake.sent[-1] == ("clear", 2)
    assert result.recounted == 1


async def test_a_lease_stale_before_the_clear_leaves_the_mark(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The lease goes stale as the pass reads the namespace's placement before the clear,
    after the last stop check: the clear is not sent and the pass ends."""
    fake = Recount(monkeypatch, _mark())
    rows = fake.rows

    async def stale_after_the_reads(c: int, org_id: int, ns_ids: list[int]) -> dict[int, Any]:
        fake.stale = bool(_sent(fake, "read"))
        return await rows(c, org_id, ns_ids)

    monkeypatch.setattr(content_recount.content_placement, "rows", stale_after_the_reads)
    with pytest.raises(pass_context.PassStopped):
        await _pass()
    assert fake.sent == [("read", 2, 0)]


class _FailingOnce:
    """The driver behind a client: its first insert fails on a read-only replica, which
    the client retries on a new connection, and makes the workers lease stale meanwhile."""

    def __init__(self, fake: Recount) -> None:
        self.fake = fake
        self.inserts = 0

    async def query(self, sql: str, parameters: Any, settings: Any, **kwargs: Any) -> Any:
        return SimpleNamespace(column_names=[], result_rows=[], summary={})

    async def insert(self, *args: Any, **kwargs: Any) -> Any:
        self.inserts += 1
        if self.inserts == 1:
            self.fake.stale = True
            raise DatabaseError("Code: 242. DB::Exception: Table is in readonly mode")
        return SimpleNamespace(summary={})


async def test_a_correction_retried_after_the_lease_went_stale_is_not_sent(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The client retries a correction insert whose first attempt failed; the lease went
    stale between the attempts, so the retry is not sent and the pass ends."""
    insert_term_counts = store.insert_term_counts
    fake = Recount(monkeypatch, _mark())
    fake.reads[2, 0] = [{(7, 0): (-1, -1)}]
    driver = _FailingOnce(fake)
    client = ch.CHClient()

    async def unguarded(*args: Any, **kwargs: Any) -> None:
        return None

    monkeypatch.setattr(type(client), "client", property(lambda self: driver))
    monkeypatch.setattr(ch, "guard_pending_schema", unguarded)
    monkeypatch.setattr(client, "_reconnect", unguarded)

    async def through_the_client(c: int, rows: list[postings.TermCount], token: str) -> None:
        await insert_term_counts(client, rows, token)  # type: ignore[arg-type]

    monkeypatch.setattr(store, "insert_term_counts", through_the_client)
    with pytest.raises(pass_context.PassStopped):
        await _pass()
    assert driver.inserts == 1 and _sent(fake, "clear") == []


async def test_a_namespace_too_large_for_one_pass_resumes_at_its_next_step(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Five ranges of a second each: the reads stop when what is left after the settle wait
    (4.5 s of 9.5, a settle wait of 5) no longer covers two steps, and the next pass starts
    at the first step not yet checked."""
    fake = Recount(monkeypatch, _mark())
    fake.postings[2] = 450
    w = -(-(1 << 64) // 5)
    result, ctx = await _pass(time_left=9.5)
    assert [lo for _, lo in _sent(fake, "read")] == [0, w, 2 * w]
    sweep = [1, 1, 2, _AT_MS, [[3 * w, postings.LAST_TERM]], [], 0]
    assert json.loads(ctx.cursor) == {"after": [1, 1, 2], "sweeps": [sweep]}
    assert result.recounted == 0 and ctx.behind
    fake.sent.clear()
    result, ctx = await _pass(ctx.cursor)
    assert [lo for _, lo in _sent(fake, "read")] == [3 * w, 4 * w]
    assert fake.sent[-1] == ("clear", 2)
    # A mark written since the cursor was left starts the namespace over.
    fake.marked[1] = [replace(_mark(), ins_time=_AT + timedelta(seconds=1))]
    fake.sent.clear()
    await _pass(json.dumps({"after": [1, 1, 2], "sweeps": [sweep]}))
    assert _sent(fake, "read")[0] == (2, 0)


async def test_a_held_step_is_read_again_after_the_walk_and_the_pass_reaches_the_next_namespace(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A namespace of ten ranges whose first range a write touches, and one behind it: the
    first pass reads past the held range until its time runs out, the next starts with the
    namespace after it and ends the first one's walk, and the pass after reads the held
    range alone."""
    fake = Recount(monkeypatch, _mark(2), _mark(3))
    fake.postings[2] = 1000
    w = -(-(1 << 64) // 10)
    fake.reads[2, 0] = [{(7, 0): (1, 1)}, {}]
    fake.written[2] = [{(7, 0)}, set()]
    result, ctx = await _pass(time_left=13.5)
    assert [lo for _, lo in _sent(fake, "read")] == [i * w for i in range(7)]
    assert result.held == 1 and ctx.behind
    sweep = [1, 1, 2, _AT_MS, [[7 * w, postings.LAST_TERM]], [[0, w - 1]], 0]
    assert json.loads(ctx.cursor)["sweeps"] == [sweep]
    fake.sent.clear()
    result, ctx = await _pass(ctx.cursor, time_left=13.5)
    assert _sent(fake, "read") == [(3, 0), (2, 7 * w), (2, 8 * w), (2, 9 * w)]
    assert ("clear", 3) in fake.sent and ("clear", 2) not in fake.sent
    assert result.recounted == 1
    assert json.loads(ctx.cursor)["sweeps"] == [[1, 1, 2, _AT_MS, [[0, w - 1]], [], 1]]
    fake.marked[1] = [_mark(2)]
    fake.sent.clear()
    result, ctx = await _pass(ctx.cursor)
    assert fake.sent == [("read", 2, 0), ("clear", 2)]
    assert result.recounted == 1 and json.loads(ctx.cursor)["sweeps"] == []


async def test_a_write_holds_a_step_whose_drift_it_cancels(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A delete batch of a copy of a document counted twice, its delta in and its head not,
    makes the drifted key read as no correction: the head it writes during the step holds
    the step, though it holds no key the step corrects, and the next walk finds the drift."""
    fake = Recount(monkeypatch, _mark())
    fake.reads[2, 0] = [{}, {(7, 0): (-1, -1)}]
    fake.written[2] = [{(7, 0)}, set()]
    result, ctx = await _pass()
    assert fake.sent == [("read", 2, 0)]
    assert (result.recounted, result.held, result.held_steps) == (0, 0, 1)
    fake.sent.clear()
    result, _ = await _pass(ctx.cursor)
    assert fake.sent == [("read", 2, 0), ("insert", 2, [(7, -1)]), ("clear", 2)]
    assert result.recounted == 1


async def test_under_steady_writes_a_walk_through_held_steps_waits_for_the_interval(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A write in every step's window holds every step: the mark stands, the corrections of
    keys no write holds are written at every walk, and a walk through held steps that runs
    out of time does not bring the next pass sooner."""
    fake = Recount(monkeypatch, _mark())
    fake.postings[2] = 1000
    w = -(-(1 << 64) // 10)
    fake.reads[2, 0] = [{(7, 0): (1, 1), (8, 0): (1, 1)}]
    fake.written[2] = [{(7, 0)}]
    result, ctx = await _pass()
    assert len(_sent(fake, "read")) == 10
    assert _sent(fake, "insert") == [(2, [(8, 1)])]
    assert json.loads(ctx.cursor)["sweeps"] == [[1, 1, 2, _AT_MS]]
    assert (result.recounted, result.held_steps) == (0, 10) and not ctx.behind
    fake.sent.clear()
    result, ctx = await _pass(ctx.cursor, time_left=13.5)
    assert [lo for _, lo in _sent(fake, "read")] == [i * w for i in range(7)]
    assert _sent(fake, "insert") == [(2, [(8, 1)])]
    assert result.recounted == 0 and not ctx.behind
    assert json.loads(ctx.cursor)["sweeps"] == [
        [1, 1, 2, _AT_MS, [[7 * w, postings.LAST_TERM]], [[0, 7 * w - 1]], 1]
    ]


async def test_a_pass_reads_walks_through_held_steps_after_every_first_walk(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A busy one-step namespace and a quiet one of twenty ranges that takes three passes:
    once the busy one walks through its held step, the passes that run out of time in the
    quiet one's first walk do not read it, and the pass after them, at the interval, does."""
    fake = Recount(monkeypatch, _mark(2), _mark(3))
    fake.written[2] = [{(7, 0)}]
    fake.postings[3] = 2000
    w = -(-(1 << 64) // 20)
    _, ctx = await _pass(time_left=13.5)
    assert _sent(fake, "read") == [(2, 0)] + [(3, i * w) for i in range(6)]
    assert ctx.behind
    fake.sent.clear()
    _, ctx = await _pass(ctx.cursor, time_left=13.5)
    assert _sent(fake, "read") == [(3, i * w) for i in range(6, 13)]
    assert ctx.behind
    fake.sent.clear()
    _, ctx = await _pass(ctx.cursor, time_left=13.5)
    assert _sent(fake, "read") == [(3, i * w) for i in range(13, 20)]
    assert ("clear", 3) in fake.sent and not ctx.behind
    fake.marked[1] = [_mark(2)]
    fake.sent.clear()
    await _pass(ctx.cursor, time_left=13.5)
    assert _sent(fake, "read") == [(2, 0)]


async def test_a_pass_cut_in_a_first_walk_waits_the_behind_interval_though_a_namespace_failed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A namespace whose read fails at every pass and ten busy one-step namespaces: the pass
    that runs out of time in a busy first walk waits the behind interval, and the next,
    whose time runs out in the walks through held steps after the failing walk, is not
    behind and waits the supervisor's retry for a pass with a failed leg."""
    from server.settings import settings
    from server.workers import registry, supervisor

    monkeypatch.setattr(settings, "knowledge_content_recount_behind_interval_seconds", 600)
    monkeypatch.setattr(settings, "worker_partial_retry_s", 3600.0)
    spec = registry.worker_spec("content_recount")
    busy = [_mark(n) for n in range(3, 13)]
    fake = Recount(monkeypatch, _mark(2), *busy)
    fake.failing.add(2)
    for m in busy:
        fake.written[m.ns_id] = [{(7, 0)}]
    _, ctx = await _pass(time_left=13.5)
    assert _sent(fake, "read") == [(n, 0) for n in range(2, 9)]
    assert ctx.behind and ctx.count == 1
    assert supervisor.next_interval_seconds(spec, ctx, partial=True) == 600
    fake.sent.clear()
    _, ctx = await _pass(ctx.cursor, time_left=13.5)
    assert _sent(fake, "read") == [(n, 0) for n in (9, 10, 11, 12, 2, 3, 4)]
    assert not ctx.behind and ctx.count == 1
    assert supervisor.next_interval_seconds(spec, ctx, partial=True, streak=2) == 7200


@pytest.mark.parametrize("fails", ["read", "insert"])
async def test_a_pass_cut_after_every_walk_failed_waits_the_partial_retry(
    monkeypatch: pytest.MonkeyPatch, fails: str
) -> None:
    """Every namespace's read fails, or every insert of its corrections is refused: the
    pass runs out of time in a first walk having moved none, so it is behind but waits the
    supervisor's retry for a pass with a failed leg, not the behind interval."""
    from server.settings import settings
    from server.workers import registry, supervisor

    monkeypatch.setattr(settings, "knowledge_content_recount_behind_interval_seconds", 600)
    monkeypatch.setattr(settings, "worker_partial_retry_s", 3600.0)
    spec = registry.worker_spec("content_recount")
    marks = [_mark(n) for n in range(2, 14)]
    fake = Recount(monkeypatch, *marks)
    if fails == "read":
        fake.failing.update(m.ns_id for m in marks)
    else:
        for m in marks:
            fake.reads[m.ns_id, 0] = [{(7, 0): (1, 1)}]

        async def refused(*args: Any) -> None:
            raise RuntimeError("TOO_MANY_PARTS")

        monkeypatch.setattr(store, "insert_term_counts", refused)
    result, ctx = await _pass(time_left=13.5)
    assert len(_sent(fake, "read")) < len(marks) and ctx.count > 1
    assert result.corrections == result.recounted == 0
    assert ctx.behind and not ctx.behind_despite_failures
    assert supervisor.next_interval_seconds(spec, ctx, partial=True) == 3600


async def test_a_full_cursor_keeps_the_walk_the_pass_ended_in(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """More busy one-step namespaces than the cursor holds, each with a head written during
    its step, then a quiet one of ten ranges with time for five: a walk through held steps
    over the whole term space keeps its mark alone, a full cursor drops such walks before
    the walk the pass ended in, and that walk resumes where it stopped."""
    busy = [_mark(n) for n in range(10, 210)]
    fake = Recount(monkeypatch, *busy, _mark(500))
    for m in busy:
        fake.written[m.ns_id] = [{(7, 0)}]
    fake.postings[500] = 1000
    w = -(-(1 << 64) // 10)
    _, ctx = await _pass(time_left=211.5)
    assert _sent(fake, "read")[-6:] == [(209, 0)] + [(500, i * w) for i in range(5)]
    assert len(ctx.cursor) <= pass_context.MAX_CURSOR and ctx.behind
    first, *rest = json.loads(ctx.cursor)["sweeps"]
    assert first == [1, 1, 500, _AT_MS, [[5 * w, postings.LAST_TERM]], [], 0]
    assert 100 < len(rest) < len(busy)
    assert rest == [[1, 1, n, _AT_MS] for n in range(10, 10 + len(rest))]
    # The busy namespaces the cursor dropped walk the term space again first; the cut walk
    # goes on at its sixth step, before any walk through held steps.
    fake.sent.clear()
    await _pass(ctx.cursor)
    reads = _sent(fake, "read")
    assert [lo for ns_id, lo in reads if ns_id == 500] == [i * w for i in range(5, 10)]
    assert reads.index((500, 9 * w)) < reads.index((10, 0))
    assert ("clear", 500) in fake.sent


def test_a_walk_keeps_the_ranges_it_held_as_runs_then_reads_them() -> None:
    ns = content_recount._Marked(1, None, _mark(), 3)  # type: ignore[arg-type]
    ns.todo = [(0, 49)]
    for lo in range(0, 50, 10):
        ns.passed(postings.RecountStep(lo, lo + 9, ()), held=lo in (0, 20, 30))
    assert (ns.todo, ns.held, ns.retry) == ([(0, 9), (20, 39)], [], True)
    # A walk that would keep more runs than the cursor holds keeps one over them all.
    ns.todo, ns.retry = [(0, 399)], False
    for lo in range(0, 400, 10):
        ns.passed(postings.RecountStep(lo, lo + 9, ()), held=lo % 20 == 0)
    assert len(ns.todo) <= content_recount._HELD_RUNS and ns.retry
    assert ns.todo[0][0] == 0 and ns.todo[-1][1] == 389


async def test_one_namespace_failing_stops_neither_the_others_nor_the_pass(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A read that fails (a memory limit, say) leaves its namespace marked and noted; the
    pass recounts the others, and the next pass starts past the last one it read."""
    fake = Recount(monkeypatch, _mark(2), _mark(3))
    fake.failing.add(2)
    result, ctx = await _pass()
    assert ("clear", 3) in fake.sent and ("clear", 2) not in fake.sent
    assert result.recounted == 1 and ctx.count == 1
    assert json.loads(ctx.cursor) == {"after": [1, 1, 3], "sweeps": []}
    # A namespace marked since, past the last one read, has its turn first; with no time
    # for more, the pass after starts at the failing one.
    fake.marked[1] = [_mark(2), _mark(5)]
    fake.state[5], fake.postings[5], fake.heavy[5] = "active", 0, {}
    fake.sent.clear()
    _, ctx = await _pass(ctx.cursor, time_left=6.0)
    assert fake.sent == [("read", 5, 0), ("clear", 5)]
    assert json.loads(ctx.cursor)["after"] == [1, 1, 5] and ctx.behind


@pytest.mark.parametrize("leaves", ["placement", "org"])
async def test_the_pass_writes_only_to_active_namespaces_of_orgs_that_take_work(
    monkeypatch: pytest.MonkeyPatch, leaves: str
) -> None:
    """Marks of `dropping` and `restoring` namespaces are not read; a namespace that leaves
    `active`, or whose org stops taking work, between the read and the write gets no
    correction and keeps its mark."""
    fake = Recount(monkeypatch, _mark(2), _mark(3), _mark(4))
    fake.state.update({3: "dropping", 4: "restoring"})
    fake.reads[2, 0] = [{(7, 0): (-1, -1)}]
    refused = iter([[], ["acme"]])

    async def rows(c: int, org_id: int, ns_ids: list[int]) -> dict[int, Any]:
        found = {n: SimpleNamespace(state=fake.state[n], generation=3) for n in ns_ids}
        if ns_ids == [2] and leaves == "placement":  # the check before the write
            found[2] = SimpleNamespace(state="dropping", generation=3)
        return found

    async def work_refused() -> list[str]:
        return next(refused) if leaves == "org" else []

    monkeypatch.setattr(content_recount.content_placement, "rows", rows)
    monkeypatch.setattr(content_recount.org_registry, "work_refused", work_refused)
    monkeypatch.setattr(
        content_recount.org_registry, "takes_work", lambda org, refused: org not in refused
    )
    result, ctx = await _pass()
    assert fake.sent == [("read", 2, 0)]
    assert result.recounted == 0 and ctx.count == 0


async def test_a_heavy_term_is_read_in_document_slices_less_its_term_df(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The corpus term, with more postings than a range holds, is left out of its range's
    read and read a document-key slice at a time; its counts summed over the slices, less
    what `term_df` holds of it, are its corrections."""
    fake = Recount(monkeypatch, _mark())
    fake.heavy[2] = {postings.CORPUS_TERM: 250}
    reads: list[list[int]] = []
    recount = fake.recount

    async def read(c: int, org_id: int, ns_id: int, lo: int, hi: int, heavy: list[int]) -> Any:
        reads.append(heavy)
        return await recount(c, org_id, ns_id, lo, hi, heavy)

    monkeypatch.setattr(store, "recount", read)
    result, _ = await _pass()
    assert reads == [[postings.CORPUS_TERM]]
    assert [s[2:] for s in _sent(fake, "slice")] == postings.key_slices(3)
    # Three slices of (1, 10) at level 0 against term_df's (2, 20), and level 1's (0, 4)
    # against none.
    assert _sent(fake, "insert") == [(2, [(0, 0), (0, 1)])]
    assert result.corrections == 2


async def test_each_read_runs_under_the_time_the_pass_can_give(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A step's statements end within half of what the pass has left after the settle wait,
    however long the read class's deadline; outside a supervised pass they keep the read
    class's."""
    monkeypatch.setattr(content_recount.ch.settings, "ch_timeout_read_s", 30.0)
    fake = Recount(monkeypatch, _mark())
    await _pass(time_left=105.0)
    assert fake.deadlines == [50]
    fake.deadlines.clear()
    await _pass()
    assert fake.deadlines == [30]


async def test_a_cursor_of_another_shape_starts_a_new_sweep(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = Recount(monkeypatch, _mark())
    shapes = (
        "[1, 2]",
        "nope",
        '{"after": 5, "sweeps": [[1], "x", null]}',
        '{"sweeps": 5}',
        json.dumps({"sweeps": [[1, 1, 2, _AT_MS, [[5, 4]], [], 0]]}),
        json.dumps({"sweeps": [[1, 1, 2, _AT_MS, [[0, 1 << 64]], [], 0]]}),
        json.dumps({"sweeps": [[1, 1, 2, _AT_MS, [], [[0, 9]], 1]]}),
        json.dumps({"sweeps": [[1, 1, 2, _AT_MS, 7, [], 0]]}),
        json.dumps({"sweeps": [[1, 1, 2, _AT_MS, [[0, 9]]]]}),
    )
    for cursor in shapes:
        fake.sent.clear()
        await _pass(cursor)
        assert fake.sent == [("read", 2, 0), ("clear", 2)]


def test_the_corrections_token_names_the_mark_and_the_read() -> None:
    ns = content_recount._Marked(1, None, _mark(), 3)  # type: ignore[arg-type]
    rows = [postings.TermCount(1, 2, 7, 0, -1, -1)]
    step = postings.RecountStep(0, 99, ())
    item = content_recount._Step(ns, step, {(7, 0): (-1, -1)}, 1_000, 0.0)
    token = content_recount._token(item, rows)
    assert token.startswith(f"term_df:recount:1:2:{_AT_MS}:1000:0:")
    marked = replace(_mark(), ins_time=_AT + timedelta(seconds=1))
    later = content_recount._Marked(1, None, marked, 3)  # type: ignore[arg-type]
    assert content_recount._token(replace(item, ns=later), rows) != token
    assert content_recount._token(replace(item, began_ms=1_001), rows) != token


async def test_clearing_a_mark_writes_its_own_insert_time() -> None:
    """The driver reads the mark's time as a naive UTC wall time and writes a naive one as
    local time, so the clear row carries it as UTC."""
    c = FakeShard()
    await store.clear_mark(c, _mark())
    ((table, (row,), _),) = c.inserts
    assert table == "pass_marks" and row["cleared"] == 1
    assert row["ins_time"] == _AT.replace(tzinfo=UTC) and row["ins_time"].tzinfo is UTC

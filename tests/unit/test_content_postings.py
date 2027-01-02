"""The postings and term counts of content namespaces
(server/knowledge/domain/content_postings.py) and the recount's steps
(server/knowledge/app/content_recount.py), with no ClickHouse: a fake shard client, and
clickhouse-local for the word split the cell's postings use and for the statistics read.
The lexical leg's plan and the term statistics are in test_content_term_stats.py."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import math
import os
import random
import re
import sys
from collections import Counter
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import MappingProxyType, SimpleNamespace
from typing import Any

import pytest
from clickhouse_connect.driver.exceptions import DatabaseError

from scripts.codegen import content_schema
from server.core import bm25, ch, ch_params, retention_stamps, rmt_carry
from server.core.ch_writes import mirrored_insert_settings
from server.core.vectors import placeholders
from server.knowledge.app import bm25 as knowledge_bm25
from server.knowledge.app import content_bm25, content_recount
from server.knowledge.domain import content_postings as postings
from server.knowledge.domain import hidden_text
from server.knowledge.domain.chunk_terms import TERM_MAX_BYTES
from server.knowledge.domain.content_postings import Chunk, ScopeStats, TermStats
from server.knowledge.domain.hidden_text import HELD, ChunkMark, HiddenSpan
from server.knowledge.store import content_metering as metering_store
from server.knowledge.store import content_postings as store
from server.knowledge.store import shard_writes
from server.knowledge.store.content_vectors import unembedded_metric
from server.workers import leader, pass_context
from tests._inner_run import run_inner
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


def _both(
    chunks: list[Chunk], *, group_index: int = 0
) -> tuple[list[postings.Posting], list[postings.Posting]]:
    return postings.posting_rows(
        org_id=1, ns_id=2, doc_key=KEY, content_version=3, group_index=group_index, chunks=chunks
    )


def _rows(chunks: list[Chunk], *, group_index: int = 0) -> list[postings.Posting]:
    return _both(chunks, group_index=group_index)[0]


def _terms(rows: list[postings.Posting]) -> list[postings.Posting]:
    return [r for r in rows if r.term != postings.CORPUS_TERM]


def test_term_ids_are_pinned_and_the_same_in_every_process() -> None:
    assert {w: postings.term_id(w) for w in PINNED} == PINNED
    code = (
        "from server.knowledge.domain.content_postings import term_id; "
        f"print([term_id(w) for w in {list(PINNED)!r}])"
    )
    env = {**os.environ, "PYTHONHASHSEED": "random"}
    out = run_inner([sys.executable, "-c", code], env=env)
    assert out.returncode == 0, out.stdout + out.stderr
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


def _pairs(chunks: list[Chunk], *, group_index: int = 0) -> list[postings.Posting]:
    return _both(chunks, group_index=group_index)[1]


def _paired(rows: list[postings.Posting]) -> dict[int, tuple[int, int, int]]:
    return {r.term: (r.term_count, r.level, r.chunk_length) for r in rows}


def test_a_chunks_pairs_are_its_adjacent_terms_once_short_words_are_dropped() -> None:
    """'of' is no term, so it is dropped before pairing: 'season america' is a pair and no
    pair holds 'of'. Each pair counts once, at the chunk's length in every word."""
    rows = _pairs([Chunk(0, "The season of America ended")])
    assert _paired(rows) == {
        postings.term_id(p): (1, postings.level(1, 5), 5)
        for p in ("the season", "season america", "america ended")
    }
    # No corpus row, and no pair's id is a word's: a word holds no space.
    assert postings.CORPUS_TERM not in _paired(rows)
    assert not {r.term for r in rows} & {r.term for r in _rows([Chunk(0, "the season of it")])}


def test_a_pair_spans_the_contexts_last_term_and_the_texts_first() -> None:
    rows = _pairs([Chunk(0, "numbers rose", "Quarterly report, q3")])
    assert _paired(rows) == {
        postings.term_id(p): (1, postings.level(1, 5), 5)
        for p in ("quarterly report", "report numbers", "numbers rose")
    }


def test_a_held_empty_or_one_term_chunk_has_no_pairs() -> None:
    held = ChunkMark(HELD, "ab" * 32, 1)
    chunks = [
        Chunk(0, "alpha beta", mark=held),
        Chunk(1, "", "context words"),
        Chunk(2, "alpha"),
        Chunk(3, "alpha of it", "an"),
    ]
    assert _pairs(chunks) == []
    # The one-term chunks have postings all the same.
    assert {r.chunk for r in _rows(chunks)} == {2, 3}


def test_a_repeated_pair_is_one_row_with_its_count_capped_as_a_terms() -> None:
    rows = _pairs([Chunk(0, "alpha beta alpha beta")])
    assert _paired(rows) == {
        postings.term_id("alpha beta"): (2, postings.level(2, 4), 4),
        postings.term_id("beta alpha"): (1, postings.level(1, 4), 4),
    }
    long = " ".join(["alpha beta"] * 70_000)
    capped = {r.term: r.term_count for r in _pairs([Chunk(0, long)])}
    assert capped[postings.term_id("alpha beta")] == (1 << 16) - 1
    assert {r.term_count for r in _terms(_rows([Chunk(0, long)]))} == {(1 << 16) - 1}


def test_a_pair_carries_its_versions_group_and_its_chunks_hidden_mark() -> None:
    mark = ChunkMark("screen", "0123456789abcdef" * 4, 1)
    rows = _pairs([Chunk(0, "alpha beta"), Chunk(1, "gamma delta", mark=mark)], group_index=9)
    assert {(r.chunk, r.group_index, r.hidden, r.hidden_passage) for r in rows} == {
        (0, 9, 0, 0),
        (1, 9, 1, 0x0123456789ABCDEF),
    }
    assert {(r.org_id, r.ns_id, r.doc_key8, r.content_version) for r in rows} == {
        (1, 2, 0x0001020304050607, 3)
    }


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
    """`TermStats.crossings` of a term's postings by level, as `store.stats_sql` keeps them:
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
        store.stats_sql(
            "org_id = {org_id:UInt64} AND ns_id IN {ns_ids:Array(UInt64)} "
            "AND term IN {terms:Array(UInt64)}"
        ),
        {"org_id": 5, "ns_ids": [1, 2, 3], "terms": [0, a, b, c]},
    )
    stats = {
        (int(r["ns_id"]), int(r["term"])): postings.term_stats(r["chunks"], r["crossings"])
        for r in found
    }
    assert len(found) == 5 and {ns for ns, _ in stats} == {1, 2}
    corpus = next(r for r in found if (int(r["ns_id"]), int(r["term"])) == (1, 0))
    assert (int(corpus["chunks"]), int(corpus["postings"])) == (9, 1850)
    held = stats[1, a]
    assert held.chunks == len(common)
    assert list(held.crossings) == _crossings(common)
    # Hundreds of levels hold postings; about a dozen are kept.
    assert len(common) > 500 and len(held.crossings) <= sum(common.values()).bit_length() + 1
    assert stats[1, b] == TermStats(2, ((40, 0, 3),))
    assert stats[1, c] == TermStats(0, ())
    assert (2, 0) not in stats
    assert stats[2, a] == TermStats(6, ((2, 0, 6),))
    terms = {t: {ns: s for (ns, u), s in stats.items() if u == t} for t in (a, b)}
    summed = postings.summed(ScopeStats(9, 1850, terms, (1, 2), {}), [a, b])
    assert (summed.n, summed.avgdl) == (9, 1850 / 9)
    assert summed.idfs == {a: bm25.idf(held.chunks + 6, 9), b: bm25.idf(2, 9)}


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


@pytest.mark.parametrize(
    ("marked", "broken", "refused", "due", "read"),
    [
        ({}, set(), [], False, [1, 1, 2, 2, 3, 3]),
        ({(2, store.UNEMBEDDED)}, set(), [], True, [1, 1, 2, 2, 3, 3]),
        ({(2, store.RECOUNT)}, set(), [], True, [1, 1, 2, 3, 3]),
        ({(2, store.RECOUNT), (2, store.UNEMBEDDED)}, set(), ["acme"], False, [1, 1, 2, 2, 3, 3]),
        ({(2, store.RECOUNT)}, {1}, [], True, [1, 2, 3, 3]),
        ({(2, store.RECOUNT)}, set(), None, False, []),
    ],
    ids=["none", "unembedded", "recount", "org-takes-no-work", "shard-down", "no-org-picked"],
)
async def test_the_recount_runs_at_start_only_when_a_namespace_is_marked(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    marked: set[tuple[int, str]],
    broken: set[int],
    refused: list[str] | None,
    due: bool,
    read: list[int],
) -> None:
    """Fails when a start with no mark of an org that takes work on any serving shard still
    runs a pass, ahead of the due time its last pass set, when a mark a writer left on
    recovering waits for that due time, when a shard is read past its own first mark, when a
    shard that does not answer stops it or is skipped without a warning naming it, or when a
    process that may pick no org reads a shard."""
    from server.knowledge.workers import content_recount as worker

    caplog.set_level(logging.WARNING, logger=content_recount.__name__)
    sent: list[int] = []

    async def marks(c: int, pass_name: str = store.RECOUNT) -> list[store.Mark]:
        sent.append(c)
        if c in broken:
            raise ConnectionError("shard down")
        return [_mark()] if (c, pass_name) in marked else []

    async def serving_shards() -> list[int]:
        return [1, 2, 3]

    async def writer_client(shard: int) -> int:
        return shard

    async def work_refused() -> list[str] | None:
        return refused

    monkeypatch.setattr(store, "marks", marks)
    monkeypatch.setattr(content_recount.content_directory, "serving_shards", serving_shards)
    monkeypatch.setattr(content_recount.content_directory, "writer_client", writer_client)
    monkeypatch.setattr(content_recount.org_registry, "work_refused", work_refused)
    monkeypatch.setattr(
        content_recount.org_registry, "takes_work", lambda org, refused: org not in refused
    )
    assert await worker.first_pass_due() is due
    assert sorted(sent) == read
    warned = [r.getMessage() for r in caplog.records if "start check" in r.getMessage()]
    assert warned == [
        f"content_recount: shard {s} did not answer the start check: ConnectionError('shard down')"
        for s in sorted(broken)
    ]


@pytest.mark.parametrize(
    ("hung", "due"),
    [
        ({1: "connect"}, True),
        ({1: "read"}, True),
        ({1: "read", 2: "connect", 3: "read"}, False),
    ],
    ids=["connect", "read", "every-shard"],
)
async def test_a_shard_that_hangs_leaves_the_start_check_to_the_others(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    hung: dict[int, str],
    due: bool,
) -> None:
    """Fails when a shard that accepts and never answers, at the connect or at a read, holds
    the start check to the supervisor's bound, which reads "not due" and leaves the mark on
    shard 3 for the daily pass, or when a shard cut at its own bound is skipped without a
    warning naming it. The supervisor's bound never fires: no "first_pass_due failed"."""
    from server.knowledge.workers import content_recount as worker
    from server.workers import registry, supervisor

    monkeypatch.setattr(supervisor, "FIRST_PASS_DUE_TIMEOUT_SECONDS", 0.4)
    monkeypatch.setattr(worker, "FIRST_PASS_DUE_TIMEOUT_SECONDS", 0.4)
    caplog.set_level(logging.WARNING)
    never = asyncio.Event()
    read: set[int] = set()

    async def writer_client(shard: int) -> int:
        if hung.get(shard) == "connect":
            await never.wait()
        return shard

    async def marks(c: int, pass_name: str = store.RECOUNT) -> list[store.Mark]:
        if hung.get(c) == "read":
            await never.wait()
        read.add(c)
        return [_mark()] if (c, pass_name) == (3, store.RECOUNT) else []

    async def serving_shards() -> list[int]:
        return [1, 2, 3]

    async def work_refused() -> list[str]:
        return []

    monkeypatch.setattr(store, "marks", marks)
    monkeypatch.setattr(content_recount.content_directory, "serving_shards", serving_shards)
    monkeypatch.setattr(content_recount.content_directory, "writer_client", writer_client)
    monkeypatch.setattr(content_recount.org_registry, "work_refused", work_refused)
    monkeypatch.setattr(content_recount.org_registry, "takes_work", lambda org, refused: True)
    assert await supervisor.first_pass_is_due(registry.worker_spec("content_recount")) is due
    assert read == {1, 2, 3} - hung.keys()
    warned = sorted(
        r.getMessage()
        for r in caplog.records
        if "start check" in r.getMessage() or "first_pass_due" in r.getMessage()
    )
    assert warned == [
        f"content_recount: shard {s} did not answer the start check: TimeoutError()"
        for s in sorted(hung)
    ]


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
    """A content shard client that records what is sent."""

    def __init__(self) -> None:
        self.inserts: list[tuple[str, list[dict[str, Any]], dict[str, Any] | None]] = []

    async def insert(
        self, table: str, rows: list[dict[str, Any]], settings: dict[str, Any] | None = None
    ) -> None:
        self.inserts.append((table, rows, settings))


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
        # The read bound each of the pass's other reads runs under, by its name.
        self.bounds: list[tuple[str, float]] = []
        # ns_id -> its live documents as the count reads them and what `metering` sums of
        # them; none: the sum is right
        self.documents: dict[int, tuple[int, int]] = {}
        # The namespaces marked for the count of their chunks without a vector, each one's
        # read of them as (found, counted, queued), and the models each namespace's
        # directory row names (one, `m1`, by default).
        self.unembedded_marked: list[store.Mark] = []
        self.unembedded: dict[int, tuple[int, int, int]] = {}
        self.models: dict[int, tuple[str, ...]] = {}
        # The counts' reads and correction rows, apart from the term counts'.
        self.counts: list[tuple[Any, ...]] = []
        self.now = 0.0
        self.stale = False
        # The (org, ns_id) of the namespaces a split moved buckets off the shard, waiting
        # for its drop.
        self.waiting: set[tuple[str, int]] = set()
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
            "unembedded_state",
        ):
            monkeypatch.setattr(store, name, getattr(self, name))
        monkeypatch.setattr(store, "documents", self.count_documents)
        monkeypatch.setattr(store, "unembedded", self.count_unembedded)
        monkeypatch.setattr(metering_store, "insert", self.insert_count)
        monkeypatch.setattr(content_recount.content_directory, "resolve", self.resolve)
        monkeypatch.setattr(content_recount.content_placement, "rows", self.rows)
        monkeypatch.setattr(content_recount.content_moves, "undropped_from", self.undropped)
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
        # Under a read's second, so a step's floor of twice the read class's bound binds
        # only where a test raises it.
        monkeypatch.setattr(content_recount.ch.settings, "ch_timeout_read_s", 0.25)

    def clock(self) -> float:
        return self.now

    async def sleep(self, seconds: float) -> None:
        self.now += seconds

    async def client(self, shard: int) -> int:
        return shard

    async def refused(self) -> list[str]:
        return []

    async def undropped(self, shard: int) -> set[tuple[str, int]]:
        assert shard == 1
        return self.waiting

    async def rows(self, c: int, org_id: int, ns_ids: list[int]) -> dict[int, Any]:
        return {
            n: SimpleNamespace(
                org_id=org_id,
                ns_id=n,
                org="acme",
                namespace=f"docs-{n}",
                state=self.state.get(n, "active"),
                generation=3,
            )
            for n in ns_ids
        }

    async def resolve(self, org: str, names: list[str]) -> Any:
        models = {n: self.models.get(int(n.removeprefix("docs-")), ("m1",)) for n in names}
        return SimpleNamespace(placed={n: SimpleNamespace(models=m) for n, m in models.items()})

    async def marks(self, c: int, pass_name: str = store.RECOUNT) -> list[store.Mark]:
        return self.marked[c] if pass_name == store.RECOUNT else list(self.unembedded_marked)

    def bound(self, read: str) -> None:
        self.bounds.append((read, ch.class_timeout_s("read")))

    async def now_ms(self, c: int) -> int:
        """The shard's clock runs 1,000 s ahead of the fake one, in milliseconds."""
        self.bound("now_ms")
        return round((1_000 + self.now) * 1000)

    async def plan(self, c: int, org_id: int, ns_id: int, span: int) -> store.Plan:
        self.bound("plan")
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
        self.bound("written_since")
        self.since.append(since_ms)
        found = self.written.get(ns_id, [set()])
        self.checked = found.pop(0) if len(found) > 1 else found[0]
        return bool(self.checked)

    async def touched(
        self, c: int, org_id: int, ns_id: int, keys: list[tuple[int, int]], since_ms: int
    ) -> set[tuple[int, int]]:
        self.bound("touched")
        self.sent.append(("touched", ns_id, sorted(keys)))
        return self.checked & set(keys)

    async def insert_term_counts(self, c: int, rows: list[postings.TermCount], token: str) -> None:
        ch._check_attempt()
        self.sent.append(("insert", rows[0].ns_id, sorted((r.term, r.chunks) for r in rows)))

    async def clear_mark(self, c: int, mark: store.Mark, pass_name: str = store.RECOUNT) -> None:
        ch._check_attempt()
        if pass_name == store.RECOUNT:
            self.sent.append(("clear", mark.ns_id))
            return
        self.unembedded_marked.remove(mark)
        self.counts.append(("cleared", mark.ns_id))

    async def count_documents(self, c: int, org_id: int, ns_id: int) -> store.Count:
        self.bound("documents")
        self.counts.append(("documents", ns_id))
        found, counted = self.documents.get(ns_id, (0, 0))
        return store.Count(found, counted)

    async def unembedded_state(
        self, c: int, org_id: int, ns_id: int, model: str, metric: str
    ) -> tuple[int, bool]:
        self.counts.append(("state", ns_id, model))
        _, counted, queued = self.unembedded[ns_id]
        return counted, bool(queued)

    async def count_unembedded(
        self, c: int, org_id: int, ns_id: int, model: str, metric: str
    ) -> store.Unembedded:
        self.counts.append(("unembedded", ns_id, model))
        if ns_id in self.failing:
            raise RuntimeError("MEMORY_LIMIT_EXCEEDED")
        found, counted, queued = self.unembedded[ns_id]
        return store.Unembedded(found, counted, queued, round((1_000 + self.now) * 1000))

    async def insert_count(self, c: int, rows: list[dict[str, Any]], token: str) -> None:
        ch._check_attempt()
        for row in rows:
            self.counts.append(("count", row["ns_id"], row["metric"], row["value"]))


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


def _timed_checks(monkeypatch: pytest.MonkeyPatch, fake: Recount, *took: float) -> list[float]:
    """Each check takes the next of `took` seconds, the last one repeated; the list returned
    gets the time each check ends."""
    ended: list[float] = []
    left = list(took)
    written_since = fake.written_since

    async def slow(*args: Any) -> bool:
        found = await written_since(*args)
        fake.now += left.pop(0) if len(left) > 1 else left[0]
        ended.append(fake.now)
        return found

    monkeypatch.setattr(store, "written_since", slow)
    return ended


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


async def test_the_documents_count_rides_one_step_and_lands_before_the_clear(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A marked namespace's live documents are read with the first step of its walk alone,
    and that step's check, which holds nothing, brings their `metering` sum to the count
    before the mark is cleared."""
    fake = Recount(monkeypatch, _mark())
    fake.postings[2] = 200
    fake.documents[2] = (5, 3)
    at_clear: list[list[tuple[Any, ...]]] = []
    clear = fake.clear_mark

    async def clear_mark(c: int, mark: store.Mark) -> None:
        at_clear.append(list(fake.counts))
        await clear(c, mark)

    monkeypatch.setattr(store, "clear_mark", clear_mark)
    result, _ = await _pass()
    assert len(_sent(fake, "read")) == 2
    assert at_clear == [[("documents", 2), ("count", 2, "documents", 2)]]
    assert (result.counted, result.held_counts, result.recounted) == (1, 0, 1)


async def test_a_held_step_holds_its_documents_count_and_the_mark_stays(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A head written during the step that carried the count holds the count with the step:
    the count may have read a batch's `metering` delta and not its head. The mark stays, and
    the walk through the held step reads the count again and decides it."""
    fake = Recount(monkeypatch, _mark())
    fake.reads[2, 0] = [{(8, 2): (1, 1)}, {}]
    fake.written[2] = [{(8, 2)}, set()]
    fake.documents[2] = (4, 3)
    result, ctx = await _pass()
    assert fake.counts == [("documents", 2)] and result.held_counts == 1
    assert _sent(fake, "clear") == []
    fake.documents[2] = (4, 4)
    result, _ = await _pass(ctx.cursor)
    assert fake.counts[1:] == [("documents", 2)]
    assert (result.counted, result.recounted) == (0, 1)
    assert _sent(fake, "clear") == [(2,)]


async def test_a_namespace_that_leaves_active_gets_no_documents_count(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = Recount(monkeypatch, _mark())
    fake.documents[2] = (1, 0)
    rows = fake.rows

    async def leaving(c: int, org_id: int, ns_ids: list[int]) -> dict[int, Any]:
        found = await rows(c, org_id, ns_ids)
        if _sent(fake, "read"):  # the check before the write
            found[2].state = "dropping"
        return found

    monkeypatch.setattr(content_recount.content_placement, "rows", leaving)
    result, _ = await _pass()
    assert fake.counts == [("documents", 2)] and _sent(fake, "clear") == []
    assert (result.counted, result.recounted) == (0, 0)


async def test_the_pass_corrects_a_marked_count_of_chunks_without_a_vector(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Each namespace marked for the count of its chunks without a vector is read under its
    serving model. One with fewer such live chunks than it counts (a chunk outside its org's
    cap whose version ended) is corrected after the settle wait and its mark cleared; one
    with chunks queued, which a drain batch may be landing, and one whose head was written
    meanwhile are held, as is one changing model, unread; one whose count is right, or 0,
    has its mark cleared with no correction."""
    fake = Recount(monkeypatch)
    fake.unembedded_marked = [_mark(n) for n in (3, 4, 5, 6, 8, 9)]
    fake.unembedded = {3: (0, 0, 0), 4: (1, 3, 0), 5: (1, 3, 2), 8: (0, 2, 0), 9: (2, 2, 0)}
    fake.models[6] = ("m1", "m2")
    fake.written[8] = [{(1, 1)}]
    result, ctx = await _pass()
    m1 = unembedded_metric("m1")
    assert fake.counts == [
        ("state", 3, "m1"),
        ("cleared", 3),
        ("state", 4, "m1"),
        ("unembedded", 4, "m1"),
        ("state", 5, "m1"),
        ("state", 8, "m1"),
        ("unembedded", 8, "m1"),
        ("state", 9, "m1"),
        ("unembedded", 9, "m1"),
        ("cleared", 9),
        ("count", 4, m1, -2),
        ("cleared", 4),
    ]
    assert (result.counted, result.held_counts) == (1, 2)
    assert [m.ns_id for m in fake.unembedded_marked] == [5, 6, 8]
    assert fake.since == [995_000, 995_000] and fake.now == 5.0 and not ctx.idle


async def test_a_pass_with_no_mark_is_idle_and_one_that_clears_a_mark_is_not(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = Recount(monkeypatch)
    _, ctx = await _pass()
    assert ctx.idle and fake.counts == []
    fake.unembedded_marked = [_mark(4)]
    fake.unembedded = {4: (3, 3, 0)}
    _, ctx = await _pass()
    assert not ctx.idle and fake.now == 0.0 and fake.unembedded_marked == []


async def test_one_namespaces_failed_count_leaves_the_others_counted(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = Recount(monkeypatch)
    fake.unembedded_marked = [_mark(4), _mark(5)]
    fake.unembedded = {4: (1, 3, 0), 5: (1, 3, 0)}
    fake.failing = {4}
    result, ctx = await _pass()
    assert ("count", 5, unembedded_metric("m1"), -2) in fake.counts and result.counted == 1
    assert [m.ns_id for m in fake.unembedded_marked] == [4]
    assert [what for what, _, _ in ctx.failures] == ["content namespace 4"]


async def test_the_counts_follow_the_walks_checks_within_the_time_they_leave(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The count of chunks without a vector is read once the walks' checks, and the marks
    they clear, are in, and a namespace's read starts only while the pass has time left
    for its settle wait: the second marked one keeps its mark for a later pass."""
    fake = Recount(monkeypatch, _mark(2))
    fake.unembedded_marked = [_mark(2), _mark(3)]
    fake.unembedded = {2: (1, 2, 0), 3: (1, 2, 0)}
    state, count = fake.unembedded_state, fake.count_unembedded

    async def after_the_clear(*args: Any) -> tuple[int, bool]:
        assert _sent(fake, "clear") == [(2,)]
        return await state(*args)

    async def a_second(*args: Any) -> Any:
        found = await count(*args)
        fake.now += 1.0
        return found

    monkeypatch.setattr(store, "unembedded_state", after_the_clear)
    monkeypatch.setattr(store, "unembedded", a_second)
    # The walk's read and settle wait take 6 s of the 11.5, and the first count's read 1 s,
    # which leaves less than the settle wait.
    result, _ = await _pass(time_left=11.5)
    assert [c for c in fake.counts if c[0] == "unembedded"] == [("unembedded", 2, "m1")]
    assert [m.ns_id for m in fake.unembedded_marked] == [3]
    assert result.counted == 1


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


async def test_a_sweeps_last_check_clears_its_mark_within_the_pass(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Ten one-step namespaces whose clears take a second each, in a 20 s pass: each mark is
    cleared by the check that ends its sweep, timed with it, so the reads stop with time
    left for the checks still to run and every clear ends within the pass."""
    fake = Recount(monkeypatch, *(_mark(n) for n in range(2, 12)))
    ended: list[float] = []
    clear_mark = fake.clear_mark

    async def slow(c: int, mark: store.Mark) -> None:
        await clear_mark(c, mark)
        fake.now += 1.0
        ended.append(fake.now)

    monkeypatch.setattr(store, "clear_mark", slow)
    result, ctx = await _pass(time_left=20.0)
    # Six reads end at 1 to 6. Before namespace 8's plan their checks run, a second each:
    # at 12, the 3 s left after the settle wait, less a check, does not cover two steps,
    # so it sends no plan.
    assert _sent(fake, "clear") == [(n,) for n in range(2, 8)]
    assert ended == [7.0, 8.0, 9.0, 10.0, 11.0, 12.0] and result.recounted == 6
    assert [read for read, _ in fake.bounds].count("plan") == 6
    assert json.loads(ctx.cursor) == {"after": [1, 1, 7], "sweeps": []} and ctx.behind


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


async def test_a_step_starts_only_while_the_pass_has_time_for_the_checks_still_to_run(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Twenty ranges of a second each and checks of 2 s, in a 30 s pass: a step starts only
    while what is left after the settle wait, less the checks still to run, each as long as
    the longest so far, covers two steps, so every check ends within the pass and the next
    pass starts at the first step not read."""
    fake = Recount(monkeypatch, _mark())
    fake.postings[2] = 2000
    w = -(-(1 << 64) // 20)
    ended = _timed_checks(monkeypatch, fake, 2.0)
    _, ctx = await _pass(time_left=30.0)
    # Six reads end at 1 to 6, and their checks run from 6 to 18. At 18, 7 s is left after
    # the settle wait, less 2 s for the next step's check: a seventh step, whose reads get
    # half of the 5 s. At 19, 6 s less two checks does not cover two steps.
    assert [lo for _, lo in _sent(fake, "read")] == [i * w for i in range(7)]
    assert fake.deadlines[-1] == 2.5
    assert ended == [8.0, 10.0, 12.0, 14.0, 16.0, 18.0, 26.0]
    sweep = [1, 1, 2, _AT_MS, [[7 * w, postings.LAST_TERM]], [], 0]
    assert json.loads(ctx.cursor) == {"after": [1, 1, 2], "sweeps": [sweep]}
    assert ctx.behind and ctx.count == 0


async def test_a_pass_without_twice_the_read_class_left_keeps_the_namespaces_turn(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A pass with 0.02 s left after the settle wait, under twice the read class's 30 s,
    sends no plan and no read that would run out of time. It notes that it had no time for
    a step, the cursor does not move past either namespace, and the next pass starts at the
    first."""
    fake = Recount(monkeypatch, _mark(2), _mark(3))
    monkeypatch.setattr(content_recount.ch.settings, "ch_timeout_read_s", 30.0)
    _, ctx = await _pass(time_left=5.02)
    assert fake.sent == [] and fake.bounds == []
    assert ctx.count == 1 and ctx.behind
    assert ctx.first() == (
        "content recount pass",
        "TimeoutError",
        "a step needs twice ch_timeout_read_s left after the settle wait",
    )
    assert json.loads(ctx.cursor) == {"after": None, "sweeps": []}
    await _pass(ctx.cursor)
    assert _sent(fake, "read") == [(2, 0), (3, 0)]


async def test_no_step_gets_less_than_the_read_class_bound(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Five ranges of a second each and a read class of 2 s, in a 9.5 s pass: a step starts
    only while what is left after the settle wait covers twice the read class's bound, so
    the first step's 2.25 s is the only bound sent, and no later step gets less than 2 s."""
    fake = Recount(monkeypatch, _mark())
    monkeypatch.setattr(content_recount.ch.settings, "ch_timeout_read_s", 2.0)
    fake.postings[2] = 450
    await _pass(time_left=9.5)
    assert fake.deadlines == [2.25]


async def test_a_check_the_pass_has_no_time_for_stops_its_namespace(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Ten one-step namespaces and checks of 2.5 s, in an 18 s pass with a 6 s settle wait:
    the steps read before any check counts them, and a check starts only while the pass has
    as much time left as the longest check so far, so every check ends within the pass and
    the namespaces whose checks do not fit keep their marks."""
    fake = Recount(monkeypatch, *(_mark(n) for n in range(2, 12)))
    monkeypatch.setattr(content_recount.settings, "knowledge_content_recount_settle_s", 6.0)
    ended = _timed_checks(monkeypatch, fake, 2.5)
    result, ctx = await _pass(time_left=18.0)
    # Seven reads end at 1 to 7. From 7 the checks run, 2.5 s each: at 17, 1 s is left, so
    # those of namespaces 6 to 8 are not run, and namespace 9 is not read.
    assert _sent(fake, "read") == [(n, 0) for n in range(2, 9)]
    assert ended == [9.5, 12.0, 14.5, 17.0]
    assert _sent(fake, "clear") == [(n,) for n in range(2, 6)] and result.recounted == 4
    assert json.loads(ctx.cursor) == {"after": [1, 1, 8], "sweeps": []}
    assert ctx.behind and ctx.count == 0


async def test_a_check_skipped_after_every_read_makes_the_pass_behind(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Three one-step namespaces and checks of 5 s, in an 18 s pass with a 6 s settle wait:
    every step is read, and the last check has no time left to run, so the pass counts as
    cut in that first walk and is behind."""
    fake = Recount(monkeypatch, *(_mark(n) for n in range(2, 5)))
    monkeypatch.setattr(content_recount.settings, "knowledge_content_recount_settle_s", 6.0)
    ended = _timed_checks(monkeypatch, fake, 5.0)
    _, ctx = await _pass(time_left=18.0)
    # Three reads end at 1 to 3, and the checks of namespaces 2 and 3 end at 12 and 17: at
    # 17, 1 s is left, so that of namespace 4 is not run.
    assert _sent(fake, "read") == [(n, 0) for n in range(2, 5)]
    assert ended == [12.0, 17.0] and _sent(fake, "clear") == [(2,), (3,)]
    assert json.loads(ctx.cursor) == {"after": [1, 1, 4], "sweeps": []}
    assert ctx.behind and ctx.count == 0


async def test_a_first_walk_cut_at_a_check_keeps_the_pass_behind_when_a_held_walk_is_cut_next(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A first walk of six ranges, then a walk through held steps, in a 30 s pass with checks
    of 2 s but the second, of 13 s: before the second walk's plan, the third check has no
    time left to run, and the second walk is cut too. The first walk's cut makes the pass
    behind."""
    fake = Recount(monkeypatch, _mark(2), _mark(3))
    fake.postings[2] = 600
    w = -(-(1 << 64) // 6)
    ended = _timed_checks(monkeypatch, fake, 2.0, 13.0, 2.0)
    _, ctx = await _pass(json.dumps({"sweeps": [[1, 1, 3, _AT_MS]]}), time_left=30.0)
    # Six reads end at 1 to 6. At 6 the checks due run: the second ends at 21, and the 9 s
    # left then is under 13 s.
    assert _sent(fake, "read") == [(2, i * w) for i in range(6)]
    assert ended == [8.0, 21.0]
    sweep = [1, 1, 2, _AT_MS, [[2 * w, postings.LAST_TERM]], [], 0]
    assert json.loads(ctx.cursor) == {"after": [1, 1, 2], "sweeps": [sweep, [1, 1, 3, _AT_MS]]}
    assert ctx.behind and ctx.count == 0


async def test_a_first_walk_cut_at_a_check_keeps_the_pass_behind_after_a_held_walk_was_cut(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Two one-step first walks, then a walk through held steps, in a 9 s pass with checks of
    2.5 s: the reads stop before the walk through held steps, and the second check then has
    no time left to run. The first walk's cut makes the pass behind."""
    fake = Recount(monkeypatch, _mark(2), _mark(3), _mark(4))
    ended = _timed_checks(monkeypatch, fake, 2.5)
    _, ctx = await _pass(json.dumps({"sweeps": [[1, 1, 4, _AT_MS]]}), time_left=9.0)
    # Two reads end at 1 and 2. At 2, the 2 s left after the settle wait does not cover two
    # steps, so namespace 4 is cut. Namespace 2's check ends at 8.5, which leaves 0.5 s for
    # that of namespace 3.
    assert _sent(fake, "read") == [(2, 0), (3, 0)]
    assert ended == [8.5] and _sent(fake, "clear") == [(2,)]
    assert json.loads(ctx.cursor) == {"after": [1, 1, 3], "sweeps": [[1, 1, 4, _AT_MS]]}
    assert ctx.behind and ctx.count == 0


async def test_a_stopped_namespaces_waiting_steps_leave_the_next_one_its_time(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Two namespaces of twenty ranges and checks of 2 s, in a 20 s pass: the first check of
    namespace 2 fails and stops it with three steps waiting, which have no check to run, so
    namespace 3 still has the time for a step and its check."""
    fake = Recount(monkeypatch, _mark(2), _mark(3))
    fake.postings[2] = fake.postings[3] = 2000
    w = -(-(1 << 64) // 20)
    ended: list[float] = []
    written_since = fake.written_since

    async def slow(c: int, org_id: int, ns_id: int, since_ms: int) -> bool:
        found = await written_since(c, org_id, ns_id, since_ms)
        fake.now += 2.0
        ended.append(fake.now)
        if ns_id == 2:
            raise RuntimeError("MEMORY_LIMIT_EXCEEDED")
        return found

    monkeypatch.setattr(store, "written_since", slow)
    _, ctx = await _pass(time_left=20.0)
    # At 8, 7 s is left after the settle wait, less one check: namespace 3's plan and step
    # get half of the 5 s, and its check ends at 16.
    assert _sent(fake, "read") == [(2, i * w) for i in range(6)] + [(3, 0)]
    assert ended == [8.0, 16.0] and ctx.count == 1
    assert [bound for read, bound in fake.bounds if read == "plan"] == [7.5, 2.5]
    assert fake.deadlines[-1] == 2.5
    sweep = [1, 1, 3, _AT_MS, [[w, postings.LAST_TERM]], [], 0]
    assert json.loads(ctx.cursor) == {"after": [1, 1, 3], "sweeps": [sweep]} and ctx.behind


async def test_a_plan_and_a_step_get_half_of_what_the_checks_waiting_leave(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Checks of 2 s, in a 40 s pass: once one is timed, the plan and the step of the next
    namespace get half of what is left after the settle wait, the check of the step waiting
    and their own."""
    fake = Recount(monkeypatch, _mark(2), _mark(3))
    fake.postings[2] = 700
    _timed_checks(monkeypatch, fake, 2.0)
    await _pass(time_left=40.0)
    # Namespace 2's seventh step is read from 18 to 19 after six checks. At 19, 16 s is
    # left after the settle wait, less that step's check and the next one: 12 s.
    assert [bound for read, bound in fake.bounds if read == "plan"] == [17.5, 6.0]
    assert fake.deadlines[-2:] == [7.5, 6.0]
    assert _sent(fake, "clear") == [(2,), (3,)]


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
    supervisor's retry for a pass with a failed leg, not the behind interval. It notes the
    failed steps alone, since it had time for them."""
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
    assert 1 < len(_sent(fake, "read")) < len(marks)
    assert ctx.count == len(_sent(fake, "read"))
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
    # A namespace marked since, past the last one read, has its turn first. With 6 s left,
    # its 1 s read and the 5 s settle wait leave no time for more: the pass does not plan
    # the failing one, and the pass after starts at it.
    fake.marked[1] = [_mark(2), _mark(5)]
    fake.state[5], fake.postings[5], fake.heavy[5] = "active", 0, {}
    fake.sent.clear()
    fake.bounds.clear()
    _, ctx = await _pass(ctx.cursor, time_left=6.0)
    assert fake.sent == [("read", 5, 0), ("clear", 5)]
    assert [read for read, _ in fake.bounds].count("plan") == 1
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


async def test_a_namespace_a_split_moved_buckets_off_waits_for_the_drop(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The split took the moved documents out of the source's counts at its flip, and their
    postings stay on the source until its drop: a recount between would count them again.
    The mark is left for a pass after the drop, which marks the namespace too."""
    fake = Recount(monkeypatch, _mark(2), _mark(3))
    fake.waiting = {("acme", 3)}
    await _pass()
    assert fake.sent == [("read", 2, 0), ("clear", 2)]
    # The drop ended: the namespace is read.
    fake.waiting = set()
    fake.sent.clear()
    await _pass()
    assert ("read", 3, 0) in fake.sent and ("clear", 3) in fake.sent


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
    fake = Recount(monkeypatch, _mark())
    monkeypatch.setattr(content_recount.ch.settings, "ch_timeout_read_s", 30.0)
    await _pass(time_left=105.0)
    assert fake.deadlines == [50]
    fake.deadlines.clear()
    await _pass()
    assert fake.deadlines == [30]


async def test_the_plan_the_shard_clock_and_the_check_get_the_pass_time(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The plan gets what a step's reads get, half of what the pass has left after the
    settle wait, and each read of a step's check half of what the pass has left, but neither
    less than the read class's 30 s; the shard's clock and the documents count are read
    within their step's bound. A pass with less than twice the read class's 30 s left after
    the settle wait sends nothing. Outside a supervised pass all keep the read class's 30 s."""
    fake = Recount(monkeypatch, _mark())
    monkeypatch.setattr(content_recount.ch.settings, "ch_timeout_read_s", 30.0)
    fake.reads[2, 0] = [{(7, 0): (-1, -1)}]
    fake.written[2] = [{(7, 0)}]
    reads = ["plan", "now_ms", "documents", "written_since", "touched"]
    # The pass starts at 0 with 3,000 s left: the plan and the step get 2,995 / 2 = 1,497.5 s.
    # The read takes 1 s and the settle wait 5 s, so the check runs at 6 and gets 2,994 / 2.
    await _pass(time_left=3000.0)
    bounds = [1497.5, 1497.5, 1497.5, 1497.0, 1497.0]
    assert fake.bounds == list(zip(reads, bounds, strict=True))
    # The next pass starts at 6 with 45 s left: 40 s after the settle wait is under twice
    # the read class's 30 s, so it sends nothing and the next pass starts at the namespace.
    fake.bounds.clear()
    _, ctx = await _pass(time_left=45.0)
    assert fake.bounds == [] and ctx.behind and ctx.count == 1
    # With 65.5 s left, the plan and the step get 60.5 / 2 = 30.25 s; the check runs with
    # 59.5 s left, and its half, 29.75 s, is raised to 30 s.
    await _pass(time_left=65.5)
    assert fake.bounds == list(zip(reads, [30.25, 30.25, 30.25, 30.0, 30.0], strict=True))
    fake.bounds.clear()
    await _pass()
    assert fake.bounds == [(read, 30.0) for read in reads]


async def test_each_statement_of_the_check_gets_half_of_what_is_left(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A step whose corrections take three statements to look up gives each half of what the
    pass has left when it is sent, so the last one still ends within the pass."""
    fake = Recount(monkeypatch, _mark())
    monkeypatch.setattr(content_recount.ch.settings, "ch_timeout_read_s", 30.0)
    drift = {(postings.LAST_TERM - term, 0): (-1, -1) for term in range(6_000)}
    assert len(list(ch_params.chunks(list(drift)))) == 3
    fake.reads[2, 0] = [drift]
    fake.written[2] = [set(list(drift)[:1])]
    touched = fake.touched

    async def slow(*args: Any) -> set[tuple[int, int]]:
        found = await touched(*args)
        fake.now += 1_000.0
        return found

    monkeypatch.setattr(store, "touched", slow)
    await _pass(time_left=3000.0)
    # The check starts at 6 with 2,994 s left, and each statement takes 1,000 s.
    assert [bound for read, bound in fake.bounds if read == "touched"] == [1497.0, 997.0, 497.0]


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


async def test_a_term_df_insert_pins_the_view_deduplication() -> None:
    """A retried `term_df` block the table drops still reaches `term_changes_mv`, and
    `term_changes` drops it only with the view setting at 1, which a server's profile or a
    `compatibility` level before 26.2 sets to 0: both `term_df` writers send it. Another
    shard table is sent its token alone, or no settings without one."""
    c = FakeShard()
    rows = [postings.TermCount(1, 2, 7, 0, 1, 1)]
    await shard_writes.insert(c, "term_df", [r._asdict() for r in rows], "tok")
    await store.insert_term_counts(c, rows, "tok")
    pinned = {**mirrored_insert_settings(), "insert_deduplication_token": "tok"}
    assert pinned["deduplicate_blocks_in_dependent_materialized_views"] == 1
    assert pinned["async_insert"] == 0
    assert [(table, sent) for table, _, sent in c.inserts] == [("term_df", pinned)] * 2

    c.inserts.clear()
    await shard_writes.insert(c, "postings", [{"term": 7}], "tok")
    await shard_writes.insert(c, "postings", [{"term": 7}])
    assert [sent for _, _, sent in c.inserts] == [{"insert_deduplication_token": "tok"}, None]


async def test_a_shard_insert_sends_a_list_of_dict_rows_as_it_stands() -> None:
    """No retention stamp, vector padding, carried column or projection reaches a shard
    table, so the client changes none of its rows: a list of dict rows goes uncopied, and
    rows with a read-only mapping among them, as a carried row can be, go as dicts of their
    values."""
    for table in content_schema.tables():
        assert not retention_stamps.stamped(table) and not rmt_carry.carries(table)
        assert not placeholders.placeholder_columns(table) and table not in ch.PROJECTED_TABLES
    c = FakeShard()
    rows: list[Any] = [{"term": 7}, {"term": 8}]
    await shard_writes.insert(c, "postings", rows)
    rows.append(MappingProxyType({"term": 9}))
    await shard_writes.insert(c, "postings", rows)
    (_, kept, _), (_, copied, _) = c.inserts
    assert kept is rows and copied is not rows
    assert [type(r) for r in copied] == [dict] * 3 and copied == [{"term": t} for t in (7, 8, 9)]


# An insert into a shard's `term_df`: the statement in any case, the table named alone or
# after its database, or a typed insert naming the table as a literal, with the call it is
# made through.
_TERM_DF_INSERT = re.compile(
    r"INSERT\s+INTO\s+(?:[\w{}.]+\.)?term_df\b"
    r"|[\w.]*\binsert\(\s*(?:\w+,\s*)?(?:table\s*=\s*)?[\"']term_df[\"']",
    re.IGNORECASE,
)


def test_every_term_df_insert_goes_through_shard_writes() -> None:
    """Fails on a `term_df` insert, a statement or a call naming the table as a literal,
    that does not go through `shard_writes.insert`, which pins the view's deduplication, and
    on a site this test does not know: a new one is added here once it does, or once it
    sends the same settings, as a move's summed copy does. A table name that reaches the
    call in a variable is not found: the content writer's `term_df` deltas reach
    `shard_writes.insert` in the list of a batch's inserts, as the fake of it in
    `test_content_writers.py` records."""
    root = Path(__file__).resolve().parents[2]
    sites = {
        path.relative_to(root).as_posix(): found
        for path in (root / "server").rglob("*.py")
        if (found := _TERM_DF_INSERT.findall(path.read_text()))
    }
    assert {path: len(found) for path, found in sites.items()} == {
        "server/knowledge/store/content_moves.py": 1,
        "server/knowledge/store/content_postings.py": 1,
    }
    # A move's copy is an INSERT … SELECT, which sends the same settings itself.
    moves = "server/knowledge/store/content_moves.py"
    assert sites.pop(moves) == ["INSERT INTO term_df"]
    assert "settings=mirrored_insert_settings()" in (root / moves).read_text()
    for found in sites.values():
        assert all(f.startswith("shard_writes.insert(") for f in found), found

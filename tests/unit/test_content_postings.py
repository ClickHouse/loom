"""The postings and term counts of content namespaces
(server/knowledge/domain/content_postings.py), their statistics cache
(server/knowledge/app/content_bm25.py) and the recount's steps
(server/knowledge/app/content_recount.py), with no ClickHouse: a fake shard client, and
clickhouse-local for the word split the cell's postings use."""

from __future__ import annotations

import json
import math
import os
import subprocess
import sys
from collections import Counter
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest

from server.core import bm25
from server.knowledge.app import bm25 as knowledge_bm25
from server.knowledge.app import content_bm25, content_recount
from server.knowledge.domain import content_postings as postings
from server.knowledge.domain import hidden_text
from server.knowledge.domain.chunk_terms import TERM_MAX_BYTES
from server.knowledge.domain.content_postings import Chunk, NamespaceStats, TermStats
from server.knowledge.domain.hidden_text import HELD, ChunkMark, HiddenSpan
from server.knowledge.store import content_postings as store
from server.workers import pass_context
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
    assert [(r.chunk, r.bucket, r.term_count, r.chunk_length) for r in corpus] == [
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
    # The row is the table's columns, no identity tuple and no insert time.
    assert postings.Posting._fields == (
        *("org_id", "ns_id", "term", "bucket", "doc_key", "content_version", "chunk"),
        *("term_count", "chunk_length", "group_index", "hidden", "hidden_passage"),
    )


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


def test_a_postings_bucket_comes_from_its_own_chunk_alone() -> None:
    assert [postings.bucket(tf, n) for tf, n in [(1, 200), (1, 50), (5, 50), (1, 1000)]] == [
        8,
        5,
        1,
        13,
    ]
    # Term counts and chunk lengths reach every bucket, from the heaviest to the lightest.
    grid = {postings.bucket(tf, n) for tf in range(1, 200) for n in range(1, 5000, 7)}
    assert grid == set(range(postings.BUCKETS))
    assert postings.bucket(60000, 3) == 0 and postings.bucket(1, 5000) == postings.BUCKETS - 1
    # More of the term weighs more, a longer chunk less.
    assert postings.bucket(4, 200) <= postings.bucket(2, 200) <= postings.bucket(1, 200)
    assert postings.bucket(2, 100) <= postings.bucket(2, 400)
    # Another chunk of the version changes no posting of this one.
    alone = _rows([Chunk(0, "alpha alpha beta")])
    beside = _rows([Chunk(0, "alpha alpha beta"), Chunk(1, " ".join(["gamma"] * 500))])
    assert [r for r in beside if r.chunk == 0] == alone


def _counts(rows: list[postings.TermCount]) -> dict[tuple[int, int], tuple[int, int]]:
    return {(r.term, r.bucket): (r.chunks, r.postings) for r in rows}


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


def test_statistics_sum_over_namespaces_as_the_cells_bm25_does() -> None:
    a, b = postings.term_id("alpha"), postings.term_id("beta")
    rows = [
        {"ns_id": 1, "term": 0, "bucket": 0, "chunks": 10, "postings": 2000},
        {"ns_id": 1, "term": a, "bucket": 0, "chunks": 2, "postings": 3},
        {"ns_id": 1, "term": a, "bucket": 5, "chunks": 1, "postings": 4},
        {"ns_id": 2, "term": 0, "bucket": 0, "chunks": 30, "postings": 3000},
        {"ns_id": 2, "term": a, "bucket": 2, "chunks": 6, "postings": 6},
        {"ns_id": 2, "term": b, "bucket": 1, "chunks": 0, "postings": 9},
    ]
    stats = postings.namespace_stats(rows)
    assert stats[1].terms[a].chunks == 3
    assert stats[1].terms[a].postings[:6] == (3, 0, 0, 0, 0, 4)
    found = postings.summed(stats.values(), [a, b])
    assert (found.n, found.avgdl) == (40, 5000 / 40)
    assert found.idfs == {a: bm25.idf(9, 40), b: bm25.idf(0, 40)}


def test_a_term_range_reads_down_to_the_bucket_that_reaches_the_read() -> None:
    counts = (10, 0, 50, 100)
    r = postings.term_range(1, 7, counts, 30)
    assert r is not None and r.last_bucket == 2
    # The 20 left of the read, a quarter more, of the bucket's 50: half its key space.
    assert r.cutoff == (1 << 127).to_bytes(16, "big")
    whole = postings.term_range(1, 7, counts, 1000)
    assert whole is not None and (whole.last_bucket, whole.cutoff) == (3, None)
    # A cut-off past the bucket's keys reads all of it.
    full = postings.term_range(1, 7, counts, 55)
    assert full is not None and (full.last_bucket, full.cutoff) == (2, None)
    assert postings.term_range(1, 7, (0, -3, 0), 30) is None
    # A count below zero is an empty bucket: stale counts move only the range.
    stale = postings.term_range(1, 7, (-5, 0, 50), 30)
    assert stale is not None and stale.last_bucket == 2


def test_a_narrow_reader_widens_its_read() -> None:
    def widen(share: float | None) -> float:
        return postings.widening(share, below=0.3, most=8.0)

    assert [widen(s) for s in (1.0, 0.3, 0.1, 0.0375, 0.03, 0.0, None)] == pytest.approx(
        [1.0, 1.0, 3.0, 8.0, 8.0, 8.0, 8.0]
    )
    t = postings.term_id("alpha")
    stats = {1: NamespaceStats(100, 1000, {t: TermStats(5, (10_000,) + (0,) * 15)})}
    (one,) = postings.ranges(stats, [t], {1: 1.0}, per_term=1000, widen_below=0.3, widen_max=8)
    (three,) = postings.ranges(stats, [t], {1: 0.1}, per_term=1000, widen_below=0.3, widen_max=8)
    assert one.cutoff is not None and three.cutoff is not None
    share = int.from_bytes(three.cutoff, "big") / int.from_bytes(one.cutoff, "big")
    assert share == pytest.approx(3.0, rel=1e-6)
    # A term the namespace does not hold reads nothing.
    assert postings.ranges(stats, [t + 1], {}, per_term=10, widen_below=0.3, widen_max=8) == []


def test_one_row_a_chunk_version() -> None:
    hit = postings.Hit(1, KEY, 3, 0, 4, 0, 0, 2.5)
    other = hit._replace(chunk=1)
    assert postings.one_per_chunk([hit, hit._replace(group_index=5), other]) == [hit, other]


def test_the_leg_statement_reads_one_range_a_term_and_only_readable_groups() -> None:
    ranges = [
        postings.TermRange(1, 7, 3, b"\x80" + bytes(15)),
        postings.TermRange(2, 7, 15, None),
    ]
    readable = store.readable_groups({1: [0, 4], 2: [1]})
    sql, params = store.leg_sql(9, ranges, {7: 1.5}, 200.0, readable, 200)
    assert sql.count("term = {t0:UInt64}") == 1 and sql.count("term = {t1:UInt64}") == 1
    assert params["k0"] == "80" + "00" * 15 and "k1" not in params
    assert (params["rn0"], params["rg0"], params["rn1"], params["rg1"]) == (1, [0, 4], 2, [1])
    assert store.readable_groups({}) == ("0", {})


def test_the_leg_reads_its_settings_when_it_runs(monkeypatch: pytest.MonkeyPatch) -> None:
    t = postings.term_id("alpha")
    stats = {1: NamespaceStats(100, 1000, {t: TermStats(5, (10_000,) + (0,) * 15)})}
    s = content_bm25.settings
    monkeypatch.setattr(s, "knowledge_content_lexical_postings_per_term", 1000)
    monkeypatch.setattr(s, "knowledge_content_lexical_widen_below_share", 0.3)
    monkeypatch.setattr(s, "knowledge_content_lexical_widen_max", 8.0)

    def cutoff(share: float) -> int:
        (r,) = content_bm25.leg_ranges(stats, [t], {1: share})
        assert r.cutoff is not None
        return int.from_bytes(r.cutoff, "big")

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


def test_the_recount_runs_on_its_interval_within_one_deadline(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.workers import registry

    monkeypatch.setattr(registry.settings, "knowledge_content_recount_interval_seconds", 600)
    monkeypatch.setattr(registry.settings, "knowledge_content_recount_behind_interval_seconds", 120)
    spec = registry.worker_spec("content_recount")
    assert spec.interval_seconds == 600 and spec.first_pass_due is not None
    assert spec.behind_interval_seconds == 120
    # The lowest interval still leaves the longest settle wait (600 s) room to write.
    assert spec.deadline_seconds() > 600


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


async def test_statistics_read_once_per_shard_cold_and_not_warm() -> None:
    content_bm25.reset_cache()
    a = postings.term_id("alpha")
    c = FakeShard(
        [
            {"ns_id": 1, "term": 0, "bucket": 0, "chunks": 4, "postings": 40},
            {"ns_id": 1, "term": a, "bucket": 2, "chunks": 2, "postings": 3},
            {"ns_id": 2, "term": 0, "bucket": 0, "chunks": 6, "postings": 60},
        ]
    )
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
    c = FakeShard([{"ns_id": 1, "term": a, "bucket": 2, "chunks": 2, "postings": 3}])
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


_AT = datetime(2026, 1, 2, 3, 4, 5, 123_000, tzinfo=UTC)


def _mark(ns_id: int = 2, org_id: int = 1) -> store.Mark:
    return store.Mark(org_id, ns_id, "acme", f"docs-{ns_id}", _AT, 90)


class Recount:
    """The recount's statements on fake shards: each namespace's marks and placement, the
    corrections each read of a term range returns in turn, and what the pass writes."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, *marks: store.Mark) -> None:
        self.marked = {1: list(marks)}
        self.state = {m.ns_id: "active" for m in marks}
        self.postings = {m.ns_id: 0 for m in marks}
        # (ns_id, lo) -> the corrections of each read, the last one repeated
        self.reads: dict[tuple[int, int], list[dict[tuple[int, int], tuple[int, int]]]] = {}
        self.failing: set[int] = set()
        self.sent: list[tuple[Any, ...]] = []
        self.now = 0.0
        for name in ("marks", "postings_count", "recount", "insert_term_counts", "clear_mark"):
            monkeypatch.setattr(store, name, getattr(self, name))
        monkeypatch.setattr(content_recount.content_placement, "rows", self.rows)
        monkeypatch.setattr(content_recount.content_directory, "client", self.client)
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

    async def postings_count(self, c: int, org_id: int, ns_id: int) -> int:
        return self.postings[ns_id]

    async def recount(
        self, c: int, org_id: int, ns_id: int, lo: int, hi: int
    ) -> list[postings.TermCount]:
        """A read takes a second of the fake clock."""
        self.now += 1.0
        self.sent.append(("read", ns_id, lo))
        if ns_id in self.failing:
            raise RuntimeError("MEMORY_LIMIT_EXCEEDED")
        found = self.reads.get((ns_id, lo), [{}])
        answer = found.pop(0) if len(found) > 1 else found[0]
        return [postings.TermCount(org_id, ns_id, t, b, *v) for (t, b), v in answer.items()]

    async def insert_term_counts(self, c: int, rows: list[postings.TermCount], token: str) -> None:
        self.sent.append(("insert", rows[0].ns_id, sorted((r.term, r.chunks) for r in rows)))

    async def clear_mark(self, c: int, mark: store.Mark) -> None:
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


async def test_the_recount_writes_what_two_reads_agree_on_then_clears_the_mark(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A batch between its count insert and its head insert at one read moves its keys at
    that read alone: the pass writes the keys both reads find alike, and keeps the mark
    until a pass whose two reads agree on every key."""
    fake = Recount(monkeypatch, _mark())
    drift, in_flight = {(7, 0): (-1, -1)}, {(8, 2): (1, 1)}
    fake.reads[2, 0] = [drift | in_flight, drift, {}]
    result, ctx = await _pass()
    assert fake.sent == [("read", 2, 0), ("read", 2, 0), ("insert", 2, [(7, -1)])]
    assert (result.corrections, result.unsettled, result.recounted) == (1, 1, 0)
    assert result.oldest_mark_s == 90 and ctx.behind
    assert json.loads(ctx.cursor) == {"at": [1, 1, 2], "marked": _AT.isoformat(), "next": 0}
    # The next pass finds the counts exact at both reads and clears the mark, after the
    # second read.
    fake.sent.clear()
    result, ctx = await _pass(ctx.cursor)
    assert fake.sent == [("read", 2, 0), ("read", 2, 0), ("clear", 2)]
    assert (result.recounted, result.oldest_mark_s, ctx.behind) == (1, 0, False)


async def test_the_second_read_waits_the_settle_time(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = Recount(monkeypatch, _mark(2), _mark(3))
    waited: list[float] = []

    async def sleep(seconds: float) -> None:
        waited.append(seconds)
        fake.now += seconds

    monkeypatch.setattr(content_recount.asyncio, "sleep", sleep)
    await _pass()
    # The first reads end at 1 and 2; each second read starts 5 after its first began.
    assert waited == [3.0, 0.0] and fake.now == 7.0


async def test_corrections_are_inserted_before_the_mark_is_cleared(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = Recount(monkeypatch, _mark())
    fake.reads[2, 0] = [{(7, 0): (-1, -1), (0, 0): (-1, -5)}]
    result, _ = await _pass()
    assert fake.sent[-2:] == [("insert", 2, [(0, -1), (7, -1)]), ("clear", 2)]
    assert (result.corrections, result.recounted) == (2, 1)


def _read_starts(fake: Recount) -> list[int]:
    return [sent[2] for sent in fake.sent if sent[0] == "read"]


async def test_a_namespace_too_large_for_one_pass_resumes_at_its_next_range(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Five ranges of a second each: the first reads stop where the second reads would no
    longer fit in the time left (13.5 s, a settle wait of 5), and the next pass starts at
    the first range not yet read alike twice."""
    fake = Recount(monkeypatch, _mark())
    fake.postings[2] = 450
    w = -(-(1 << 64) // 5)
    result, ctx = await _pass(time_left=13.5)
    assert _read_starts(fake) == [0, w, 2 * w, 3 * w] * 2
    assert json.loads(ctx.cursor) == {"at": [1, 1, 2], "marked": _AT.isoformat(), "next": 4 * w}
    assert result.recounted == 0 and ctx.behind
    fake.sent.clear()
    result, ctx = await _pass(ctx.cursor)
    assert _read_starts(fake) == [4 * w, 4 * w] and fake.sent[-1] == ("clear", 2)
    # A mark written since the cursor was left starts the namespace over.
    fake.marked[1] = [replace(_mark(), ins_time=_AT + timedelta(seconds=1))]
    fake.sent.clear()
    await _pass(json.dumps({"at": [1, 1, 2], "marked": _AT.isoformat(), "next": 4 * w}))
    assert _read_starts(fake)[0] == 0


async def test_a_range_whose_reads_differ_holds_the_namespaces_progress(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = Recount(monkeypatch, _mark())
    fake.postings[2] = 300
    w = -(-(1 << 64) // 3)
    fake.reads[2, w] = [{(7, 0): (1, 1)}, {}, {}]
    result, ctx = await _pass()
    assert result.unsettled == 1 and json.loads(ctx.cursor)["next"] == w
    fake.sent.clear()
    result, _ = await _pass(ctx.cursor)
    assert _read_starts(fake) == [w, 2 * w] * 2 and result.recounted == 1


async def test_one_namespace_failing_stops_neither_the_others_nor_the_walk(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A read that fails (a memory limit, say) leaves its namespace marked and noted; the
    pass recounts the others, and the next pass starts past it."""
    fake = Recount(monkeypatch, _mark(2), _mark(3))
    fake.failing.add(2)
    result, ctx = await _pass()
    assert ("clear", 3) in fake.sent and ("clear", 2) not in fake.sent
    assert result.recounted == 1 and ctx.count == 1 and ctx.behind
    assert json.loads(ctx.cursor) == {"at": [1, 1, 4]}
    # A namespace marked since, past the failing one, has its turn first; with no time for
    # more, the pass after starts at the failing one.
    fake.marked[1] = [_mark(2), _mark(5)]
    fake.state[5], fake.postings[5] = "active", 0
    fake.sent.clear()
    _, ctx = await _pass(ctx.cursor, time_left=6.0)
    assert fake.sent == [("read", 5, 0), ("read", 5, 0), ("clear", 5)]
    assert json.loads(ctx.cursor)["at"] == [1, 1, 2]


@pytest.mark.parametrize("leaves", ["placement", "org"])
async def test_the_pass_writes_only_to_active_namespaces_of_orgs_that_take_work(
    monkeypatch: pytest.MonkeyPatch, leaves: str
) -> None:
    """Marks of `dropping` and `restoring` namespaces are not read; a namespace that leaves
    `active`, or whose org stops taking work, between the reads and the write gets no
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
    assert {ns for what, ns, *_ in fake.sent} == {2}
    assert [what for what, *_ in fake.sent] == ["read", "read"]
    assert result.recounted == 0 and ctx.count == 0


async def test_clearing_a_mark_writes_its_own_insert_time() -> None:
    c = FakeShard()
    await store.clear_mark(c, _mark())
    ((table, (row,), _),) = c.inserts
    assert table == "pass_marks" and row["cleared"] == 1 and row["ins_time"] == _AT

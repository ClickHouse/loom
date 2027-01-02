"""A content search (server/knowledge/{domain,store,app}/content_search.py). On
clickhouse-local: one candidate statement a shard returns the vector leg's best code scores,
the lexical leg's readable postings within each term's read scored by BM25, each namespace's
`placement` row and the bitmaps' counts; a read cut at a level scans its own range; past the
setting's ranges a term's cut reads share ranges, split where they read the fewest levels
past their own, with the same hits and scores and more rows read; a statement of both legs
for a query of 500 words and a definition of 100 over 240 namespaces, a copy source withheld
in each, runs under the server's default parse limits at the setting's default and its cap,
less the commonest words, which the search drops; the plan's model of a statement counts no
fewer syntax nodes than ClickHouse does; words read whole in one namespace, one condition,
return the rows and select the granules of a condition a word; completion reads
`chunk_terms` by the big-endian posting key and scores every query term; the page reads each
candidate's newest head, refuses what is not live, not readable, outside the label scope,
withheld, hidden (but for a passage its head shows) or not shared, reads the passing page
candidates' segments, and reads each table once. On fakes: C and the budget by the resolved
scope's class, fusion with ties by key over the setting's depth or what main's search fuses
for a deeper page, the vector leg rescored as deep, the page's margin and refills, hedging
on a process's own p95 under the request's query ids, a losing statement's kill on the
`ch_cluster` cluster, the answer times' window read at each call, each stage timed whole by
its class and each cut-off setting aside the later stages' p99 with its floor, every stage
bounded by its cut-off or the deadline, a shard whose plan fails or runs late sent no
statement, an embed past its cut-off leaving the lexical leg alone, a shard that fails at
any later stage losing its part alone, completion's losses apart from the recall sample, an
early page's coverage and its wait for a shard not timed, one statement a shard, a moved
namespace's retry, a follow-up's moved or restoring namespace left out, a restricted reader
at the planner's widening, each namespace widened by the caller's share of it in a plan made
off the event loop, a statement of 1,000 words binding fewer than 1,000 values each in
bounds, measured as built, a long query's glossary statement in bounds, a plan's dropped
words noted on the search's ledger row, and a shard whose statement passes a limit with no
word sent none.
A query's pair reads are one branch of `pair_postings`, each row weighed by what the shard
read of its pair, and completion scores with the words' IDFs alone.
tests/integration/test_content_search_pg.py runs a search on ClickHouse and Postgres."""

from __future__ import annotations

import asyncio
import base64
import collections
import contextlib
import functools
import json
import os
import threading
import time
from collections.abc import Callable, Collection, Iterator, Mapping, Sequence
from dataclasses import replace
from datetime import datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any, cast
from uuid import uuid4

import numpy as np
import pytest
from annotated_types import Le
from clickhouse_connect.driver.binding import format_bind_value

from server.core import (
    bm25,
    ch,
    ch_params,
    ch_request_cost,
    content_directory,
    pg,
    request_work,
    scan_slots,
    ttl_cache,
)
from server.core.content_directory import Entry, Resolution, ShardRange
from server.core.content_placement import Placed
from server.core.errors import AuthInsufficientError, BackendUnavailableError
from server.core.label_scope import LabelScope
from server.core.read_envelope import LegCoverage
from server.core.single_flight import SingleFlight
from server.core.tag_sql import TagFilter
from server.insights.domain.analysis import LOG_TEXT_CUT
from server.knowledge.api.models_knowledge import KnowledgeSearchInput
from server.knowledge.app import access_scope, content_bm25, recall_check, vector_leg
from server.knowledge.app import content_search as app
from server.knowledge.domain import content_glossary
from server.knowledge.domain import content_postings as postings
from server.knowledge.domain import content_search as domain
from server.knowledge.domain import vector_lists as vl
from server.knowledge.domain.access_groups import (
    NIL_SOURCE,
    AccessScope,
    BitmapRow,
    HeadTerms,
)
from server.knowledge.domain.content_postings import (
    Hit,
    PairRead,
    ScopeStats,
    TermRead,
    TermStats,
)
from server.knowledge.domain.content_seal import DocumentKey
from server.knowledge.domain.content_search import Fused, Ranked
from server.knowledge.domain.content_vectors import code_scores, int8_of, sign_code
from server.knowledge.domain.date_range import DateRange
from server.knowledge.domain.vector_lists import Candidate, Rescored, Slice, SliceStats
from server.knowledge.store import content_search as store
from server.knowledge.store import content_term_stats, vector_codes
from server.knowledge.store.content_search import HeadCheck, PageKey, ShardAnswer
from server.observability.budget_shape import budget_shape_var
from server.observability.event_args import request_work_columns
from server.settings import Settings, settings
from server.settings.catalog import OP_SHAPE_BUDGETS_P99_MS, parse_probe_table
from tests.unit import _unfiltered_statements, clickhouse_local
from tests.unit.clock_fake import ManualClock
from tests.unit.test_vector_leg import (
    _QUERY_LOG,
    ANA,
    BOB,
    DIM,
    NS,
    ORG,
    Shard,
    _bitmaps,
    _codes,
    _doc,
    _wide,
)

needs_ch = pytest.mark.skipif(clickhouse_local.CLICKHOUSE is None, reason="needs clickhouse")

G_ANA, G_BOB = b"A" * 16, b"B" * 16
# The lexical weight `knowledge.search` serves when its caller names none.
LEXICAL = KnowledgeSearchInput.model_fields["lexical_weight"].default


class SearchShard(Shard):
    """A content shard's search tables on clickhouse-local, recording each statement's
    settings; a query id, which clickhouse-local takes as no setting, is recorded only."""

    TABLES: tuple[str, ...] = (
        *Shard.TABLES,
        "postings",
        "pair_postings",
        "chunk_terms",
        "heads",
        "segments",
        "access_groups",
        "access_members",
    )

    async def query_all(
        self, sql: str, params: dict[str, Any] | None = None, settings: dict[str, Any] | None = None
    ) -> list[dict[str, Any]]:
        self.sent.append((sql, settings))
        local = {k: v for k, v in (settings or {}).items() if k != "query_id"}
        return clickhouse_local.run(["USE loom"], sql, params, path=self.path, settings=local)


@pytest.fixture
def shard(tmp_path: Path) -> SearchShard:
    return SearchShard(tmp_path)


def _scope(*principals: bytes, terms: HeadTerms | None = None) -> AccessScope:
    return AccessScope(frozenset(principals), {NS: terms or HeadTerms()}, frozenset({NS}))


def _posting(term: int, doc: int, *, level: int = 0, count: int = 1, group: int = 1) -> Any:
    return postings.Posting(ORG, NS, term, level, doc, 100 + doc, 0, count, 10, group, 0, 0)


def _insert(shard: SearchShard, table: str, rows: Sequence[Any]) -> None:
    shard.insert(table, [r._asdict() if hasattr(r, "_asdict") else r for r in rows])


ALPHA, BETA = postings.term_id("alpha"), postings.term_id("beta")


# -- the candidate statement ----------------------------------------------------------------


@needs_ch
async def test_one_statement_returns_both_legs_each_namespaces_placement_and_its_counts(
    shard: SearchShard,
) -> None:
    rng = np.random.default_rng(3)
    vectors = rng.normal(size=(30, DIM)).astype(np.float32)
    _codes(shard, vectors)
    _wide(shard, [1], 30)
    _bitmaps(shard, [BitmapRow(BOB, NIL_SOURCE, (3,), 1)])
    # Docs 1 to 3 hold alpha under the namespace-wide group, doc 4 under bob's alone.
    _insert(
        shard,
        "postings",
        [
            _posting(ALPHA, 1, count=3),
            _posting(BETA, 1),
            _posting(ALPHA, 2, count=2),
            _posting(ALPHA, 3),
            _posting(ALPHA, 4, count=5, group=3),
        ],
    )
    placed = {"org_id": ORG, "ns_id": NS, "generation": 1, "state": "active", "cell": 3}
    shard.insert("placement", [{**placed, "org": "acme", "namespace": "docs"}])
    queries = {"m": vector_codes.leg_query(rng.normal(size=DIM).astype(np.float32))}
    idfs = {ALPHA: 1.5, BETA: 0.5}
    reads = [TermRead(NS, ALPHA), TermRead(NS, BETA)]
    slices = [Slice(NS, "m", 0)]
    sql, params, run_with = store.candidate_sql(
        ORG, [NS], slices, queries, _scope(ANA), reads, idfs, 10.0, keep=10, lexical=5, coarse=64
    )
    assert run_with == {}
    client: Any = shard
    found = await store.candidates(
        client,
        1,
        ORG,
        sql,
        params,
        store.candidate_settings(threads=32, min_rows=1000, query_id="q1"),
    )
    # One statement, and its settings.
    [(_, sent)] = shard.sent
    assert sent == {
        **ch.SHARD_KEYED_READ,
        **LOG_TEXT_CUT,
        "max_threads": 32,
        "merge_tree_min_rows_for_concurrent_read": 1000,
        "query_id": "q1",
    }
    # The vector leg's best 10 by code score, equal scores by key.
    codes = np.array([sign_code(int8_of(v).values) for v in vectors], dtype=np.uint64)
    scores = code_scores(codes, queries["m"].words)
    best = sorted(range(30), key=lambda i: (-int(scores[i]), i))[:10]
    assert [(c.shard, c.doc_key, c.code) for c in found.vector] == [
        (1, _doc(i), int(scores[i])) for i in best
    ]
    # Ana reads docs 1 to 3 and not bob's doc 4; doc 1 scores both terms.
    assert [h.doc_key8 for h in found.lexical] == [1, 2, 3]

    def score(tf: int, idf: float) -> float:
        return bm25.term(float(tf), idf, dl=10, avgdl=10.0)

    assert found.lexical[0].score == pytest.approx(score(3, 1.5) + score(1, 0.5), rel=1e-6)
    assert found.lexical[2].score == pytest.approx(score(1, 1.5), rel=1e-6)
    assert found.placed == {NS: Placed(ORG, NS, 1, "active", 3, "acme", "docs")}
    assert found.counted == {NS: (30, 30)}
    # Of a namespace spread over shards, both legs keep the documents whose keys the shard
    # owns: every code row here is of keys beginning with 8 zero bytes, outside 2 to 6. A
    # pair read of one row spends its limit on an owned key: doc 6, past doc 1's.
    _insert(shard, "pair_postings", [_posting(PAIR, 1), _posting(PAIR, 6)])
    sql, params, _ = store.candidate_sql(
        ORG,
        [NS],
        slices,
        queries,
        _scope(ANA),
        reads,
        idfs,
        10.0,
        keep=10,
        lexical=5,
        coarse=64,
        owned={NS: (2, 6)},
        pair_reads=[PairRead(NS, PAIR, 1)],
        rarer_idfs={PAIR: 1.0},
        n=30,
        pair_chunks={PAIR: 30},
    )
    settings_ = store.candidate_settings(threads=32, min_rows=1000, query_id="q2")
    found = await store.candidates(client, 1, ORG, sql, params, settings_)
    assert found.vector == [] and sorted(h.doc_key8 for h in found.lexical) == [2, 3, 6]


def test_the_statement_reads_no_table_by_key_but_postings_and_scans_codes_at_the_defaults() -> None:
    queries = {"m": vector_codes.leg_query(np.ones(DIM, dtype=np.float32))}
    sql, params, _ = store.candidate_sql(
        ORG,
        [NS, NS + 1],
        [Slice(NS, "m", 0), Slice(NS + 1, "m", 12)],
        queries,
        _scope(ANA),
        [TermRead(NS, ALPHA, 3, 1 << 60), TermRead(NS + 1, ALPHA, limit=10)],
        {ALPHA: 1.0},
        10.0,
        keep=10,
        lexical=800,
        coarse=8,
    )
    assert sql.startswith(store.CANDIDATES)
    assert sql.count("FROM vector_codes") == 1 and sql.count("FROM postings") == 2
    for table in ("heads", "segments", "vectors ", "chunk_terms"):
        assert f"FROM {table}" not in sql
    scan = ", ".join(f"{k} = {v}" for k, v in ch.SHARD_SCAN_READ.items())
    assert f"SETTINGS {scan})" in sql
    # Each slice's lists beside its namespace's partition key, and the lexical keep.
    assert "(ns_id, model) IN {slices:" in sql and params["x_keep"] == 800
    # A follow-up below a bound reads the vector leg alone.
    after = Candidate(1, NS, "m", _doc(1), 101, 0, 3)
    sql, _, _ = store.candidate_sql(
        ORG,
        [NS],
        [Slice(NS, "m", 0)],
        queries,
        _scope(ANA),
        [TermRead(NS, ALPHA)],
        {ALPHA: 1.0},
        10.0,
        keep=10,
        lexical=800,
        coarse=8,
        after=after,
    )
    assert "FROM postings" not in sql and "a_score" in sql


@needs_ch
async def test_each_namespaces_read_of_a_term_takes_its_own_levels_and_keys_below_its_cut(
    shard: SearchShard,
) -> None:
    other = NS + 1
    for ns in (NS, other):
        _wide(shard, [1], 1, ns=ns)
    # Each a posting of alpha or beta at (level, posting key), in two namespaces.
    _insert(
        shard,
        "postings",
        [
            _posting(ALPHA, 5, level=1),
            _posting(ALPHA, 3, level=2),
            _posting(ALPHA, 4, level=2),
            _posting(ALPHA, 1, level=3),
            _posting(BETA, 7, level=9),
            _posting(BETA, 8, level=2),
            _posting(ALPHA, 15, level=1)._replace(ns_id=other),
            _posting(ALPHA, 13, level=5)._replace(ns_id=other),
            _posting(ALPHA, 11, level=7)._replace(ns_id=other),
            _posting(BETA, 17, level=4)._replace(ns_id=other),
            _posting(BETA, 18, level=1)._replace(ns_id=other),
        ],
    )
    scope = AccessScope(
        frozenset({ANA}), {NS: HeadTerms(), other: HeadTerms()}, frozenset({NS, other})
    )

    async def read(reads: list[TermRead], ns_ids: Sequence[int] = (NS, other)) -> set[int]:
        sql, params, _ = store.candidate_sql(
            ORG, list(ns_ids), [], {}, scope, reads, {ALPHA: 1.0, BETA: 1.0}, 10.0,
            keep=20, lexical=20, coarse=8,
        )  # fmt: skip
        client: Any = shard
        found = await store.candidates(client, 1, ORG, sql, params, {})
        return {h.doc_key8 for h in found.lexical}

    assert await read([TermRead(NS, ALPHA, 2, 4)]) == {5, 3}
    assert await read([TermRead(NS, ALPHA, 3)]) == {5, 3, 4}
    assert await read([TermRead(NS, ALPHA)]) == {5, 3, 4, 1}
    # Each namespace its own cut of the same term, in the one statement.
    cuts = [TermRead(NS, ALPHA, 2), TermRead(other, ALPHA, 6)]
    assert await read(cuts) == {5, 15, 13}
    # A cut beside another namespace's whole read of the term stops at its own level.
    assert await read([TermRead(NS, ALPHA, 2), TermRead(other, ALPHA)]) == {5, 15, 13, 11}
    # Reads with a limit take their best in (level, key) order in each of their namespaces,
    # as many as the largest limit.
    limited = [TermRead(NS, BETA, limit=1), TermRead(other, BETA, limit=1)]
    assert await read(limited) == {8, 18}
    mixed = [TermRead(NS, BETA, limit=1), TermRead(other, BETA, limit=2)]
    assert await read(mixed) == {8, 7, 18, 17}
    # A shard reads only the namespaces it holds.
    assert await read([*cuts, *limited], ns_ids=[other]) == {15, 13, 18}


PAIR = postings.term_id("alpha beta")


def _pair_posting(doc: int, *, ns: int = NS, count: int = 1, group: int = 1) -> Any:
    return _posting(PAIR, doc, count=count, group=group)._replace(ns_id=ns)


def test_each_pair_read_is_a_scan_of_its_own_and_none_leaves_the_statement() -> None:
    reads = [TermRead(NS, ALPHA), TermRead(NS + 1, ALPHA, 3, 1 << 60), TermRead(NS, BETA, limit=4)]
    idfs = {ALPHA: 1.5, BETA: 0.5}
    words: dict[str, Any] = {"org_id": ORG}
    alone = store.lexical_sql(words, [NS, NS + 1], reads, idfs, 10.0, 20)
    weighed = {"org_id": ORG}
    same = store.lexical_sql(
        weighed, [NS, NS + 1], reads, idfs, 10.0, 20, rarer_idfs={PAIR: 2.0}, n=1000,
        pair_chunks={PAIR: 100},
    )  # fmt: skip
    assert same == alone and weighed == words and "pair_postings" not in alone
    other = postings.term_id("beta gamma")
    paired = [
        PairRead(NS, PAIR, 30),
        PairRead(NS + 1, PAIR, 50),
        PairRead(NS + 1, other, 50),
        # On another shard: not in this one's statement.
        PairRead(NS + 5, PAIR, 70),
    ]
    params: dict[str, Any] = {"org_id": ORG}
    sql = store.lexical_sql(
        params, [NS, NS + 1], reads, idfs, 10.0, 20, pair_reads=paired,
        rarer_idfs={PAIR: 2.0, other: 1.0}, n=1000, pair_chunks={PAIR: 100, other: 40},
    )  # fmt: skip
    # A scan of pair_postings a (namespace, pair) read in order to its own limit, under its
    # namespace's bitmaps alone, beside the words' reads as they were.
    assert sql.count("FROM pair_postings") == 3 and sql.count("FROM postings") == 2
    k = sorted([PAIR, other]).index(other) + 1
    assert (
        "(SELECT *, _pl[3] AS lim, bitmapContains(_r1, group_index) AS readable "
        "FROM pair_postings WHERE org_id = {org_id:UInt64} AND ns_id = {rn1:UInt64} "
        f"AND term = _pt[{k}] ORDER BY level, doc_key8 LIMIT _pl[3])"
    ) in sql
    assert sql.count("SETTINGS max_block_size = 256, read_in_order_use_buffering = 0") == 1
    assert "(ns_id, term) IN" not in sql.split("UNION ALL (WITH")[1]
    assert (params["x_pair_terms"], params["x_pair_limits"]) == (
        sorted([PAIR, other]),
        [30, 50, 50],
    )
    assert (params["x_rarer_terms"], params["x_rarer_idfs"]) == ([PAIR, other], [2.0, 1.0])
    # Each pair's chunks beside its id, which the statement looks it up by.
    assert params["x_n"] == 1000 and "_pc[indexOf(_pt, term)]" in sql
    assert params["x_pair_chunks"] == [{PAIR: 100, other: 40}[t] for t in params["x_pair_terms"]]
    assert {k: v for k, v in params.items() if k in words} == words


def _pair_scope(*ns_ids: int) -> AccessScope:
    return AccessScope(frozenset({ANA}), dict.fromkeys(ns_ids, HeadTerms()), frozenset(ns_ids))


async def _pair_scores(
    shard: SearchShard,
    reads: Sequence[PairRead],
    *,
    rarer: float,
    n: int = 1000,
    chunks: Mapping[int, int] | None = None,
) -> dict[int, float]:
    """Each chunk's lexical score on `shard` from alpha read whole in namespace NS and the
    pair `reads`, the pair's rarer word's IDF `rarer` and each pair's counted chunks on the
    shard `chunks`, 100 of the pair's by default."""
    ns_ids = sorted({NS, *(r.ns_id for r in reads)})
    sql, params, _ = store.candidate_sql(
        ORG, ns_ids, [], {}, _pair_scope(*ns_ids), [TermRead(NS, ALPHA)], {ALPHA: 1.5}, 10.0,
        keep=20, lexical=100, coarse=8, pair_reads=reads, rarer_idfs={PAIR: rarer}, n=n,
        pair_chunks=chunks or {PAIR: 100},
    )  # fmt: skip
    client: Any = shard
    found = await store.candidates(client, 1, ORG, sql, params, {})
    return {h.doc_key8: h.score for h in found.lexical}


def _weight(tf: int, idf: float) -> float:
    return bm25.term(float(tf), idf, dl=10, avgdl=10.0)


@needs_ch
async def test_a_pair_row_weighs_with_the_rows_read_or_its_rarer_words_idf(
    shard: SearchShard,
) -> None:
    other = NS + 1
    for ns in (NS, other):
        _wide(shard, [1], 1, ns=ns)
    # The pair in docs 1 to 3 of one namespace, twice in doc 1, and in doc 4 of the other;
    # alpha in docs 1 and 5.
    pairs = [_pair_posting(1, count=2), _pair_posting(2), _pair_posting(3)]
    _insert(shard, "pair_postings", [*pairs, _pair_posting(4, ns=other)])
    _insert(shard, "postings", [_posting(ALPHA, 1), _posting(ALPHA, 5)])

    def each(limit: int, *ns_ids: int) -> list[PairRead]:
        return [PairRead(ns, PAIR, limit) for ns in ns_ids or (NS,)]

    # Read whole, 3 rows under a limit of 5: their count against the shard's 100 chunks,
    # each pair row beside the words' in its chunk's score.
    whole = bm25.idf(3, 100)
    assert await _pair_scores(shard, each(5), rarer=0.7) == pytest.approx(
        {1: _weight(1, 1.5) + _weight(2, whole), 2: _weight(1, whole), 3: _weight(1, whole),
         5: _weight(1, 1.5)}
    )  # fmt: skip
    # Cut at a limit of 3: the rarer word's IDF, an upper bound on the pair's frequency...
    assert (await _pair_scores(shard, each(3), rarer=0.7))[2] == pytest.approx(_weight(1, 0.7))
    # ... never below the rows read, against the scope's N: so with a rarer word the
    # statistics do not hold yet.
    cut = await _pair_scores(shard, each(3), rarer=bm25.idf(0, 1000))
    assert cut[2] == pytest.approx(_weight(1, bm25.idf(3, 1000)))
    # Cut in one namespace and read whole in the other, the bound holds for both, and the
    # rows read count the shard's of both.
    both = await _pair_scores(shard, each(3, NS, other), rarer=9.0)
    assert both[4] == pytest.approx(_weight(1, bm25.idf(4, 1000)))
    both = await _pair_scores(shard, each(3, NS, other), rarer=0.7)
    assert both[4] == pytest.approx(_weight(1, 0.7))
    # Read whole in both: the shard's rows against its chunks.
    both = await _pair_scores(shard, each(5, NS, other), rarer=0.7)
    assert both[4] == pytest.approx(_weight(1, bm25.idf(4, 100)))
    # Two pairs read whole, each against the chunks of the namespaces that read it.
    second = postings.term_id("beta gamma")
    _insert(shard, "pair_postings", [_posting(second, 5)])
    reads = [*each(5), PairRead(NS, second, 5)]
    two = await _pair_scores(shard, reads, rarer=0.7, chunks={PAIR: 100, second: 40})
    assert two[2] == pytest.approx(_weight(1, bm25.idf(3, 100)))
    assert two[5] == pytest.approx(_weight(1, 1.5) + _weight(1, bm25.idf(1, 40)))


@needs_ch
async def test_a_pair_counts_the_rows_n_counts_and_trails_no_stale_shard_count(
    shard: SearchShard,
) -> None:
    # Group 1 is namespace-wide; group 2 lists ana alone, as a mirrored source's documents.
    _wide(shard, [1], 1)
    _bitmaps(shard, [BitmapRow(ANA, NIL_SOURCE, (2,), 1)])
    # The pair in 2 visible namespace-wide chunks, a hidden one, and 50 that ana reads by
    # her group alone: the shard counts 10 chunks, the visible namespace-wide ones.
    hidden = _pair_posting(3)._replace(hidden=1)
    listed = [_pair_posting(d, group=2) for d in range(10, 60)]
    _insert(shard, "pair_postings", [_pair_posting(1), _pair_posting(2), hidden, *listed])
    _insert(shard, "postings", [_posting(ALPHA, 1)])
    reads = [PairRead(NS, PAIR, 100)]
    # Read whole: 2 counted rows of the 53 read, against the shard's 10, and ana finds all.
    found = await _pair_scores(shard, reads, rarer=0.7, chunks={PAIR: 10})
    assert len(found) == 53 and found[20] == pytest.approx(_weight(1, bm25.idf(2, 10)))
    # A shard whose statistics count no chunk yet, or fewer than the pair's counted rows:
    # the rarer word's bound, never below the rows counted.
    for trailing in (0, 1):
        found = await _pair_scores(shard, reads, rarer=0.7, chunks={PAIR: trailing})
        assert found[20] == pytest.approx(_weight(1, 0.7))
        found = await _pair_scores(shard, reads, rarer=9.0, chunks={PAIR: trailing})
        assert found[20] == pytest.approx(_weight(1, bm25.idf(2, 1000)))


@needs_ch
async def test_a_pair_read_reads_about_its_limit_of_a_long_list(shard: SearchShard) -> None:
    _wide(shard, [1], 1)
    # 200,000 rows of the pair over four parts, a hundred a level: far past the limit.
    for part in range(4):
        shard.run(
            "INSERT INTO pair_postings (org_id, ns_id, term, level, doc_key8, content_version, "
            "chunk, term_count, chunk_length, group_index) "
            f"SELECT {ORG}, {NS}, {PAIR}, intDiv(number, 100), sipHash64(number, {part}), 1, 0, "
            "1, 10, 1 FROM numbers(50000)"
        )
    ns_ids = [NS]
    sql, params, run_with = store.candidate_sql(
        ORG, ns_ids, [], {}, _pair_scope(NS), [TermRead(NS, ALPHA)], {ALPHA: 1.5}, 10.0,
        keep=20, lexical=20, coarse=8, pair_reads=[PairRead(NS, PAIR, 1000)],
        rarer_idfs={PAIR: 0.7}, n=1000, pair_chunks={PAIR: 100},
    )  # fmt: skip
    rows, read = clickhouse_local.rows_read(
        sql, params, path=shard.path, settings=run_with, setup=["USE loom"]
    )
    assert len([r for r in rows if int(r["kind"]) == 1]) == 20
    # The limit, and a few granules of 256 rows in each part: not the list's 200,000.
    assert read <= 1000 + 4 * 4 * 256


@needs_ch
async def test_a_cut_read_scans_its_own_range_beside_a_whole_read_that_runs_further(
    shard: SearchShard,
) -> None:
    other = NS + 1
    for ns in (NS, other):
        _wide(shard, [1], 1, ns=ns)
    # 100,000 postings of alpha in one namespace, a hundred a level, and two in the other at
    # level 900.
    shard.run(
        "INSERT INTO postings (org_id, ns_id, term, level, doc_key8, content_version, chunk, "
        "term_count, chunk_length, group_index) "
        f"SELECT {ORG}, {NS}, {ALPHA}, intDiv(number, 100), sipHash64(number), 1, 0, 1, 10, 1 "
        "FROM numbers(100000)"
    )
    _insert(
        shard,
        "postings",
        [_posting(ALPHA, doc, level=900)._replace(ns_id=other) for doc in (1, 2)],
    )
    scope = AccessScope(
        frozenset({ANA}), {NS: HeadTerms(), other: HeadTerms()}, frozenset({NS, other})
    )
    # The first namespace's target ends where level 12 ends: it reads the levels before 13.
    reads = [TermRead(NS, ALPHA, 13), TermRead(other, ALPHA)]
    sql, params, run_with = store.candidate_sql(
        ORG, [NS, other], [], {}, scope, reads, {ALPHA: 1.0}, 10.0,
        keep=10, lexical=5000, coarse=8,
    )  # fmt: skip
    rows, read = clickhouse_local.rows_read(
        sql, params, path=shard.path, settings=run_with, setup=["USE loom"]
    )
    assert len([r for r in rows if int(r["kind"]) == 1]) == 1300 + 2
    # Its range and the other's, each with at most a granule either side: none of the levels
    # to 900 the other namespace's read runs to.
    assert read <= 1300 + 2 + 4 * 2048


@needs_ch
async def test_past_the_settings_ranges_a_terms_cut_reads_share_ranges_with_the_same_hits(
    shard: SearchShard, monkeypatch: pytest.MonkeyPatch
) -> None:
    ns_ids = [NS + i for i in range(4)]
    for ns in ns_ids:
        _wide(shard, [1], 1, ns=ns)
    # 10,000 postings of alpha and of beta in each namespace, a hundred a level, the
    # namespace's place in each posting key: each chunk holds both terms.
    shard.run(
        "INSERT INTO postings (org_id, ns_id, term, level, doc_key8, content_version, chunk, "
        "term_count, chunk_length, group_index) "
        f"SELECT {ORG}, ns, term, intDiv(number, 100), number * 16 + ns - {NS}, 1, 0, 1, 10, 1 "
        f"FROM numbers(10000) ARRAY JOIN {ns_ids} AS ns ARRAY JOIN [{ALPHA}, {BETA}] AS term"
    )
    scope = AccessScope(frozenset({ANA}), dict.fromkeys(ns_ids, HeadTerms()), frozenset(ns_ids))
    # Each term's own cut in each namespace, alpha's last one half way into its level.
    cuts = {
        ALPHA: [(3, 0), (30, 0), (60, 0), (61, 6150 * 16)],
        BETA: [(40, 0), (5, 0), (45, 0), (90, 0)],
    }
    reads = [
        TermRead(ns, term, lv, key)
        for term, levels in cuts.items()
        for ns, (lv, key) in zip(ns_ids, levels, strict=True)
    ]

    def read(ranges: int) -> tuple[str, dict[int, list[list[int]]], dict[int, float], int]:
        monkeypatch.setattr(settings, "knowledge_content_lexical_cut_ranges", ranges)
        sql, params, run_with = store.candidate_sql(
            ORG, ns_ids, [], {}, scope, reads, {ALPHA: 1.0, BETA: 2.0}, 10.0,
            keep=10, lexical=30_000, coarse=8,
        )  # fmt: skip
        rows, read = clickhouse_local.rows_read(
            sql, params, path=shard.path, settings=run_with, setup=["USE loom"]
        )
        runs: dict[int, list[list[int]]] = {}
        for term, run in zip(params["x_run_term"], params["x_run_ns"], strict=True):
            runs.setdefault(term, []).append(run)
        # A chunk scores its terms' IDFs: 1 from alpha's read alone, 2 from beta's, 3 both.
        hits = {int(r["doc_key8"]): float(r["bm25"]) for r in rows if int(r["kind"]) == 1}
        return sql, runs, hits, read

    sql, _, exact, ranged = read(8)
    assert "transform(ns_id" not in sql
    assert collections.Counter(exact.values()) == {3.0: 11450, 1.0: 4000, 2.0: 6550}
    # Four ranges: beta's cuts, which would read more levels past their own, split first,
    # then alpha's, each where its parts read the fewest.
    sql, runs, shared, wider = read(4)
    assert runs == {
        ALPHA: [ns_ids[:2], ns_ids[2:]],
        BETA: [[ns_ids[1], ns_ids[0], ns_ids[2]], [ns_ids[3]]],
    }
    assert sql.count("transform(ns_id, _un[") == 2 * 3
    # The same hits and scores, each term's own cut in each namespace. The rows read run to
    # each range's deepest cut-off: past the exact reads' 15,450 of alpha and 18,000 of
    # beta, alpha's levels 3 to 29 in the first namespace and its level 60 and half its
    # level 61 in the third, and beta's levels 5 to 44 in the second and 40 to 44 in the
    # first, and at most a granule either side of each range.
    assert shared == exact
    assert ranged < wider <= 15450 + 18000 + 2700 + 150 + 4000 + 500 + 8 * 2 * 2048
    # However few the ranges, one a term, to its deepest cut-off.
    _, runs, fewest, _ = read(1)
    assert fewest == exact
    assert runs == {ALPHA: [ns_ids], BETA: [[ns_ids[1], ns_ids[0], ns_ids[2], ns_ids[3]]]}


def _per_word(
    sql: str, params: Mapping[str, Any], idfs: Mapping[int, float]
) -> tuple[str, dict[str, Any]]:
    """The reference a candidate statement of grouped whole reads must match: `sql` with
    each word read whole in a condition of its own, and every query word's IDF of `idfs`
    bound, and its values."""
    out = dict(params)
    j = 0
    groups = zip(params["x_whole_terms"], params["x_whole_ns"], strict=True)
    for g, (terms, namespaces) in enumerate(groups, 1):
        each = []
        for t in terms:
            out[f"xt{j}"], out[f"xn{j}"] = t, namespaces
            each.append(f"(term = {{xt{j}:UInt64}} AND ns_id IN {{xn{j}:Array(UInt64)}})")
            j += 1
        sql = sql.replace(f"(term IN _wt[{g}] AND ns_id IN _wn[{g}])", " OR ".join(each))
    out["x_terms"], out["x_idfs"] = list(idfs), [float(v) for v in idfs.values()]
    return sql, out


# The words of a long query, each a term of the postings `_long_postings` writes.
LONG = [postings.term_id(f"word{i}") for i in range(470)]


def _long_postings(shard: SearchShard, ns_ids: Sequence[int] = (NS,), chunks: int = 3000) -> None:
    """`chunks` chunks in each of `ns_ids`, each holding ten of `LONG`'s words at counts of
    1 to 3 and a level of their own, all of group 1, which the caller reads."""
    for ns in ns_ids:
        _wide(shard, [1], 1, ns=ns)
    terms = ", ".join(map(str, LONG))
    shard.run(
        "INSERT INTO postings (org_id, ns_id, term, level, doc_key8, content_version, chunk, "
        "term_count, chunk_length, group_index) "
        f"SELECT {ORG}, ns, [{terms}][(number * 7 + k * 13) % {len(LONG)} + 1], "
        "(number + k) % 1024, number * 16, 1, 0, 1 + k % 3, 10 + number % 50, 1 "
        f"FROM numbers({chunks}) ARRAY JOIN range(10) AS k ARRAY JOIN {list(ns_ids)} AS ns"
    )


@needs_ch
async def test_words_read_whole_in_one_namespace_return_the_rows_of_a_condition_a_word(
    shard: SearchShard,
) -> None:
    _long_postings(shard)
    # Every word's IDF, of those read and of 20 more no read reaches.
    idfs = {t: 0.5 + (i % 17) / 4 for i, t in enumerate(LONG)}
    cases = [[TermRead(NS, t) for t in LONG[:n]] for n in (64, 100, 200, 368, 450)]
    cases.append([TermRead(NS, t, limit=40) for t in LONG[:450]])
    client: Any = shard
    for reads in cases:
        sql, params, _ = store.candidate_sql(
            ORG, [NS], [], {}, _scope(ANA), reads, idfs, 30.0, keep=10, lexical=5000, coarse=8
        )
        assert len(params["x_whole_terms"]) <= 1 and len(params["x_terms"]) == len(reads)
        grouped = await store.candidates(client, 1, ORG, sql, params, {})
        each = await store.candidates(client, 1, ORG, *_per_word(sql, params, idfs), {})
        # The same candidates, scores and order, best first, equal scores by key.
        assert len(grouped.lexical) > 1000 and grouped.lexical == each.lexical


def _granules(shard: SearchShard, sql: str, params: Mapping[str, Any]) -> list[str]:
    """The parts, granules and ranges each read of `postings` in `sql` selects by its
    indexes (EXPLAIN indexes = 1)."""
    # Its text quotes the caller's principals' bytes as they are.
    explained = clickhouse_local._raw(
        f"USE loom; EXPLAIN indexes = 1 {sql} FORMAT TSVRaw", dict(params), path=shard.path
    )
    out: list[str] = []
    reading = False
    for line in (raw.lstrip(" │├└─") for raw in explained.decode(errors="replace").splitlines()):
        if line.startswith("ReadFromMergeTree"):
            reading = line == "ReadFromMergeTree (loom.postings)"
        elif reading and line.startswith(("Parts:", "Granules:", "Ranges:")):
            out.append(line)
    return out


@needs_ch
async def test_a_condition_of_words_read_whole_selects_the_granules_of_a_condition_a_word(
    shard: SearchShard,
) -> None:
    # 5,000 postings of each of 50 words in each of four namespaces, about two granules and
    # a half a word.
    ns_ids = [NS + i for i in range(4)]
    for ns in ns_ids:
        _wide(shard, [1], 1, ns=ns)
    shard.run(
        "INSERT INTO postings (org_id, ns_id, term, level, doc_key8, content_version, chunk, "
        f"term_count, chunk_length, group_index) SELECT {ORG}, ns, t, intDiv(number, 50), "
        f"number, 1, 0, 1, 10, 1 FROM numbers(5000) ARRAY JOIN {ns_ids} AS ns "
        f"ARRAY JOIN {LONG[:50]} AS t"
    )
    # Words read whole in the first three namespaces, others in the fourth alone, and one
    # cut in all four: two conditions of whole reads and a range.
    reads = [TermRead(ns, t) for t in LONG[:6] for ns in ns_ids[:3]]
    reads += [TermRead(ns_ids[3], t) for t in LONG[10:14]]
    reads += [TermRead(ns, LONG[20], 2, 1 << 63) for ns in ns_ids]
    scope = AccessScope(frozenset({ANA}), dict.fromkeys(ns_ids, HeadTerms()), frozenset(ns_ids))
    idfs = dict.fromkeys(LONG[:21], 1.0)
    sql, params, _ = store.candidate_sql(
        ORG, ns_ids, [], {}, scope, reads, idfs, 10.0, keep=10, lexical=100, coarse=8
    )
    assert sorted(params["x_whole_ns"]) == [ns_ids[:3], ns_ids[3:]]
    grouped = _granules(shard, sql, params)
    # The key's index selects the granules of those reads alone, the same as a condition a
    # word selects.
    assert grouped == _granules(shard, *_per_word(sql, params, idfs))
    # The last index the read passes is the primary key's.
    key = [line for line in grouped if line.startswith("Granules:")][-1]
    selected, total = (int(n) for n in key.split()[1].split("/"))
    assert 0 < selected < total


def test_a_terms_cut_reads_split_where_they_read_the_fewest_levels_past_their_own() -> None:
    # Term 7's reads, (level, key, namespace), out of order, and term 9's one read.
    seven = [(40, 0, 3), (2, 5, 1), (41, 0, 4), (3, 0, 2), (90, 0, 5), (2, 1, 6)]
    cut = {7: seven, 9: [(5, 0, 1)]}
    # Within the ranges: a read a range, in (level, key) order.
    assert [run for _, run in store._runs(cut, 7)] == [[r] for r in sorted(seven)] + [[(5, 0, 1)]]
    # Past them: a run a term, then term 7's, the one run of more than one read, splits
    # where its parts read the fewest levels past their own: 2 more in the first run, 1 in
    # the second.
    assert store._runs(cut, 4) == [
        (7, [(2, 1, 6), (2, 5, 1), (3, 0, 2)]),
        (7, [(40, 0, 3), (41, 0, 4)]),
        (7, [(90, 0, 5)]),
        (9, [(5, 0, 1)]),
    ]
    # However few the ranges, a range a term.
    assert [len(run) for _, run in store._runs(cut, 1)] == [6, 1]
    # Evenly spread cut-offs split into even runs.
    even = {7: [(level, 0, level) for level in range(12)]}
    assert [len(run) for _, run in store._runs(even, 4)] == [3, 3, 3, 3]
    # Past them, exactly the ranges: a long term beside terms of one read each, or many
    # terms of as many reads.
    long = {1: [(lv, 0, lv) for lv in range(1000)], 2: [(1, 0, 1)], 3: [(2, 0, 2)]}
    assert [term for term, _ in store._runs(long, 64)] == [1] * 62 + [2, 3]
    many = {t: [(lv, 0, lv) for lv in range(100)] for t in range(14)}
    assert len(store._runs(many, 64)) == 64
    # The run that would read the most levels past its own splits first, whatever its term.
    far = {1: [(0, 0, 1), (1, 0, 2)], 2: [(0, 0, 1), (50, 0, 2)]}
    assert store._runs(far, 3) == [
        (1, [(0, 0, 1), (1, 0, 2)]),
        (2, [(0, 0, 1)]),
        (2, [(50, 0, 2)]),
    ]
    # Reads cut in one level end apart by their keys: term 1's, at level 500 in 64
    # namespaces with keys spread over the level, would read 31.5 levels past their own in
    # one run, more than term 2's, at levels 0 to 63, once those are split in eight.
    one = [(500, k << 58, k) for k in range(64)]
    two = [(level, 0, 100 + level) for level in range(64)]
    runs = store._runs({1: one, 2: two}, 64)
    assert [len(run) for term, run in runs if term == 1] == [8] * 8
    assert sum(store._past(run) for _, run in runs) == pytest.approx(3.5 + 8)


def _bounds(name: str) -> list[int]:
    """The setting `name`'s default and its cap, as the catalog declares them."""
    field = Settings.model_fields[name]
    (cap,) = [cast(int, m.le) for m in field.metadata if isinstance(m, Le)]
    return [cast(int, field.default), cap]


def cut_ranges_bounds() -> list[int]:
    """The cut-ranges setting's default and its cap."""
    return _bounds("knowledge_content_lexical_cut_ranges")


def pair_reads_cap() -> int:
    """The pair-reads setting's cap."""
    return _bounds("knowledge_content_lexical_pair_reads")[1]


# The namespaces of the widest statement the tests build: both legs over each, a copy source
# withheld in each and each spread over two shards, which a shard's candidate statement
# holds under the server's default parse limits.
WIDEST = 240
# The server's default parse limits: the nodes of a statement's syntax tree and the bytes of
# its text.
MAX_AST_ELEMENTS, MAX_QUERY_SIZE = 50_000, 262_144


def widest_scope(caller: frozenset[bytes], ns_ids: Sequence[int]) -> AccessScope:
    """A scope of `ns_ids` that withholds a copy source in each, which gives each namespace
    the longest bitmap expression it has in the statement: its rows less that source's."""
    terms = HeadTerms(copy_sources=frozenset({str(uuid4())}))
    return AccessScope(caller, dict.fromkeys(ns_ids, terms), frozenset(ns_ids))


def widest_query(words: int) -> str:
    """A query of `words` words, the definition's term "alpha beta" first."""
    return " ".join(["alpha", "beta", *(f"word{i}" for i in range(words - 2))])


def widest_names(words: int) -> list[str]:
    """A definition's other names, `words` words in all, four to a name."""
    return [" ".join(f"name{i}x{j}" for j in range(4)) for i in range(words // 4)]


def _words(prefix: str, count: int) -> list[int]:
    return [postings.term_id(f"{prefix}{i}") for i in range(count)]


def _slices(ns_ids: Sequence[int]) -> dict[tuple[int, int], int]:
    """Each of `ns_ids` over shards 1 and 2."""
    return {(ns, shard): 500 for ns in ns_ids for shard in (1, 2)}


def widest_stats(ns_ids: Sequence[int], query: str, names: Sequence[str]) -> ScopeStats:
    """The statistics of `query` and `names` over `ns_ids` (`_slices`): the query's `i`th
    word in `1 + i` chunks of each namespace, past any target at a level of the namespace's
    own, so a range that several namespaces share reads past some of their cut-offs, but in
    those whose id is `i` modulo 5, whose statistics hold none of it, so it is cut in four
    namespaces of five and read to a limit in the fifth; and each name's word in one chunk
    of each, read whole there."""
    terms = content_bm25.query_terms(query)
    held: dict[int, dict[int, TermStats]] = {}
    for i, t in enumerate(terms):
        held[t] = {
            ns: TermStats(1 + i, ((ns % 64, 0, 1 << 40),)) for ns in ns_ids if ns % 5 != i % 5
        }
    one = dict.fromkeys(ns_ids, TermStats(1, ((0, 0, 10),)))
    held |= {t: one for name in names for t in content_glossary.name_terms(name)}
    return ScopeStats(10**8, 10**9, held, tuple(ns_ids), _slices(ns_ids))


# What makes a plan, of only the words given unless None (`content_search._lexical_plan`).
Planner = Callable[[Collection[int] | None], postings.LexicalPlan]


def widest_plan(
    stats: ScopeStats, query: str, names: Sequence[str], access: AccessScope
) -> tuple[Planner, content_glossary.Synonyms]:
    """What makes the plan of `query` over `stats` for the caller of `access`, with a
    definition the query names as "alpha beta" that looks for `names`, as a search makes it
    under the settings, and the definition's names."""
    leg = content_glossary.synonyms(query, ["alpha beta", *names], ["alpha beta"], list(names))
    assert leg is not None
    terms, pairs = content_bm25.query_terms(query), content_bm25.query_pairs(query)
    return functools.partial(app._lexical_plan, stats, terms, pairs, leg, {}, access), leg


def widest_statement(
    org_id: int,
    access: AccessScope,
    plan: postings.LexicalPlan,
    leg: content_glossary.Synonyms | None,
    query: np.ndarray,
) -> tuple[str, dict[str, Any], dict[str, Any]]:
    """Shard 1's candidate statement of `plan` over the namespaces of `access`, with the
    glossary leg's `leg` if any: each namespace a slice probing 8 lists and spread over
    shards, so each read bounded to the keys shard 1 owns of it."""
    ns_ids = sorted(access.terms)
    return store.candidate_sql(
        org_id, ns_ids, [Slice(ns, "m", 8) for ns in ns_ids], {"m": vector_codes.leg_query(query)},
        access, plan.reads, plan.summed.idfs, 10.0, keep=10, lexical=1600, coarse=8,
        synonyms=leg, room=5, owned=dict.fromkeys(ns_ids, (0, (1 << 63) - 1)),
        pair_reads=plan.pair_reads, rarer_idfs=plan.rarer_idfs, n=plan.summed.n,
        pair_chunks=plan.pair_chunks.get(1, {}),
    )  # fmt: skip


def fitted(
    org_id: int,
    access: AccessScope,
    make: Planner,
    leg: content_glossary.Synonyms | None,
    query: np.ndarray,
) -> tuple[postings.LexicalPlan, tuple[str, dict[str, Any], dict[str, Any]]]:
    """The plan `make` makes as the search sends it, less the words shard 1's statement
    cannot hold within the limits measured on it (`content_search._fitted`), and that
    statement (`widest_statement`)."""

    def build(shard: int, planned: postings.LexicalPlan) -> Any:
        return widest_statement(org_id, access, planned, leg, query)

    plan, statements = app._fitted(make(None), {1: sorted(access.terms)}, build, make, leg)
    return plan, statements[1]


def dropped_commonest(
    plan: postings.LexicalPlan, leg: content_glossary.Synonyms, stats: ScopeStats
) -> bool:
    """Whether the words `plan` dropped are as many as it says, and each in no fewer of
    `stats`' chunks than any word it reads."""
    read = {r.term for r in plan.reads}
    dropped = [t for t in leg.terms() if t not in read]
    chunks = functools.partial(postings.chunks_of, stats)
    return len(dropped) == plan.dropped and max(map(chunks, read)) <= min(map(chunks, dropped))


def statement_fields(params: Mapping[str, Any], run_with: Mapping[str, Any]) -> int:
    """The form fields a candidate statement sends: its values and its settings."""
    return len(params) + len(app._run_settings(run_with, "q"))


def cut_everywhere(ns_ids: Sequence[int]) -> tuple[ScopeStats, list[int]]:
    """Statistics over `ns_ids` (`_slices`) of 80 words: 40 cut in each namespace, past any
    target, and 40 the statistics hold in none, so read to a limit in each."""
    cut, limited = _words("cut", 40), _words("limited", 40)
    deep = dict.fromkeys(ns_ids, TermStats(1, ((0, 0, 1 << 40),)))
    stats = ScopeStats(10**8, 10**9, dict.fromkeys(cut, deep), tuple(ns_ids), _slices(ns_ids))
    return stats, [*cut, *limited]


def widest_value(params: Mapping[str, Any]) -> int:
    """The bytes of the statement's largest bound value, as the driver renders it."""
    return max(len(format_bind_value(v).encode()) for v in params.values())


@needs_ch
@pytest.mark.parametrize("ranges", cut_ranges_bounds())
async def test_the_widest_statement_of_a_long_query_holds_the_defaults_less_its_commonest_words(
    shard: SearchShard, monkeypatch: pytest.MonkeyPatch, ranges: int
) -> None:
    monkeypatch.setattr(settings, "knowledge_content_lexical_cut_ranges", ranges)
    monkeypatch.setattr(settings, "knowledge_content_lexical_pair_reads", pair_reads_cap())
    ns_ids = list(range(NS, NS + WIDEST))
    query, names = widest_query(500), widest_names(100)
    stats, access = widest_stats(ns_ids, query, names), widest_scope(frozenset({ANA}), ns_ids)
    make, leg = widest_plan(stats, query, names, access)
    plan, (sql, params, run_with) = fitted(ORG, access, make, leg, np.ones(DIM, np.float32))
    # 500 words and a definition of 100 words over 240 namespaces at the cut ranges' default
    # and cap: the search reads the rarest, the names' words among them, and drops the
    # commonest.
    assert plan.dropped > 0 and dropped_commonest(plan, leg, stats)
    # The names' words, read whole in every namespace, are one condition.
    assert len(params["x_whole_terms"]) == 1 and len(params["x_whole_terms"][0]) == 100
    # Each query word it reads is cut, in the setting's ranges or a range a word past
    # them, and read to a limit in a fifth of the namespaces.
    cut = {r.term for r in plan.reads if r.level is not None}
    assert set(params["x_run_term"]) == cut
    assert len(params["x_run_term"]) == max(len(cut), ranges)
    assert len(params["x_limited"]) >= WIDEST // 5
    assert len(sql.encode()) < MAX_QUERY_SIZE and statement_fields(params, run_with) < 1000
    assert widest_value(params) <= ch_params.FIELD_BYTES
    client: Any = shard
    found = await store.candidates(client, 1, ORG, sql, params, run_with)
    assert not found.vector and not found.lexical and set(found.counted) <= set(ns_ids)


@pytest.mark.parametrize("namespaces", [1, WIDEST])
def test_a_statement_of_a_thousand_words_binds_fewer_than_a_thousand_values_each_in_bounds(
    monkeypatch: pytest.MonkeyPatch, namespaces: int
) -> None:
    monkeypatch.setattr(settings, "knowledge_content_lexical_pair_reads", pair_reads_cap())
    ns_ids = list(range(NS, NS + namespaces))
    query, names = widest_query(1000), widest_names(100)
    stats, access = widest_stats(ns_ids, query, names), widest_scope(frozenset({ANA}), ns_ids)
    make, leg = widest_plan(stats, query, names, access)
    plan, (sql, params, run_with) = fitted(ORG, access, make, leg, np.ones(DIM, np.float32))
    # Its values and settings are fields of one request, which ClickHouse refuses past
    # 1,000, and each value is one field, refused past 128 KiB. One namespace reads every
    # word.
    assert statement_fields(params, run_with) < 1000
    assert widest_value(params) <= ch_params.FIELD_BYTES
    assert len(sql.encode()) < MAX_QUERY_SIZE
    assert bool(plan.dropped) == (namespaces > 1)


def test_words_cut_and_read_to_a_limit_everywhere_keep_each_value_in_bounds_and_all_that_fit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Each read's values are elements of one array.
    ns_ids = list(range(NS, NS + WIDEST))
    stats, words = cut_everywhere(ns_ids)
    access = widest_scope(frozenset({ANA}), ns_ids)

    def build(shard: int, plan: postings.LexicalPlan) -> Any:
        return store.candidate_sql(
            ORG, ns_ids, [], {}, access, plan.reads, plan.summed.idfs, 10.0, keep=10,
            lexical=1600, coarse=8,
        )  # fmt: skip

    make = functools.partial(app._lexical_plan, stats, words, [], None, {}, access)
    planned = make(None)
    assert planned.dropped == 0
    plan, statements = app._fitted(planned, {1: ns_ids}, build, make, None)
    assert plan.dropped > 0 and plan.bound == "value"
    assert widest_value(statements[1][1]) <= ch_params.FIELD_BYTES
    # It keeps the rarest, the words read to a limit, as many as the bound holds of their
    # (namespace, word) pairs, and then as many of the commoner cut words as the other
    # arrays hold: a word that does not fit is dropped and the commoner ones are still
    # tried. Every word read would pass the bound.
    limited = [w for w in planned.kept if w in words[40:]]
    cut = [w for w in planned.kept if w in words[:40]]
    assert planned.kept == (*limited, *cut)
    some, more = [w for w in plan.kept if w in limited], [w for w in plan.kept if w in cut]
    assert plan.kept == (*some, *more) == (*limited[: len(some)], *cut[: len(more)])
    assert some and more
    # One word more of either kind passes a limit.
    for next_word in (limited[len(some)], cut[len(more)]):
        trial = postings.unpaired(planned, {*plan.kept, next_word})
        assert app._sizes(build(1, trial)).passed()
    assert widest_value(build(1, planned)[1]) > ch_params.FIELD_BYTES


def test_commoner_words_read_whole_stay_beside_the_rare_cut_words_a_value_holds() -> None:
    # 30 rare words cut in each of 240 namespaces, each withholding a copy source, and 20
    # commoner words read whole in each, which the plan reads all of: the keys of the rare
    # words' cut reads pass a value's bound, and the commoner words, which add no cut read,
    # are all kept. The search builds the plan's statement and the one it sends, not one a
    # word.
    ns_ids = list(range(NS, NS + WIDEST))
    rare, common = _words("rare", 30), _words("common", 20)
    deep = dict.fromkeys(ns_ids, TermStats(1, ((0, 0, 1 << 40),)))
    few = dict.fromkeys(ns_ids, TermStats(5, ((0, 0, 10),)))
    held = {**dict.fromkeys(rare, deep), **dict.fromkeys(common, few)}
    stats = ScopeStats(10**8, 10**9, held, tuple(ns_ids), _slices(ns_ids))
    access = widest_scope(frozenset({ANA}), ns_ids)
    built = []

    def build(shard: int, plan: postings.LexicalPlan) -> Any:
        built.append(plan)
        return store.candidate_sql(
            ORG, ns_ids, [], {}, access, plan.reads, plan.summed.idfs, 10.0, keep=10,
            lexical=1600, coarse=8,
        )  # fmt: skip

    make = functools.partial(app._lexical_plan, stats, [*rare, *common], [], None, {}, access)
    planned = make(None)
    assert planned.dropped == 0
    plan, statements = app._fitted(planned, {1: ns_ids}, build, make, None)
    some = [w for w in plan.kept if w in rare]
    assert plan.kept == (*some, *common) and some == rare[: len(some)]
    assert (plan.dropped, plan.bound) == (30 - len(some), "value") and 0 < len(some) < 30
    assert not app._sizes(statements[1]).passed() and len(built) == 2


class _Statements:
    """What builds a shard's candidate statement of a plan over `ns_ids` with no vector leg,
    keeping each plan it built."""

    def __init__(self, ns_ids: Sequence[int], access: AccessScope) -> None:
        self.ns_ids, self.access = ns_ids, access
        self.built: list[postings.LexicalPlan] = []

    def __call__(self, shard: int, plan: postings.LexicalPlan) -> Any:
        self.built.append(plan)
        return store.candidate_sql(
            ORG, self.ns_ids, [], {}, self.access, plan.reads, plan.summed.idfs, 10.0, keep=10,
            lexical=1600, coarse=8,
        )  # fmt: skip


def test_words_of_mixed_reads_keep_what_a_build_a_word_keeps_in_two_builds() -> None:
    # 48 words over 240 namespaces, each withholding a copy source: the `i`th word's list
    # past any target in the first 5i namespaces, so cut there, and in no statistics
    # elsewhere, so read to a limit there. Rarest first, each word reads more ranges cut and
    # fewer to a limit than the one before, so no later word reads as much of both as one
    # that did not fit. The search keeps what building the statement a word at a time keeps,
    # in two builds: the plan's statement and the one it sends.
    ns_ids = list(range(NS, NS + WIDEST))
    words = _words("mixed", 48)
    deep = TermStats(1, ((0, 0, 1 << 40),))
    held = {t: dict.fromkeys(ns_ids[: 5 * i], deep) for i, t in enumerate(words)}
    stats = ScopeStats(10**8, 10**9, held, tuple(ns_ids), _slices(ns_ids))
    access = widest_scope(frozenset({ANA}), ns_ids)
    build = _Statements(ns_ids, access)
    make = functools.partial(app._lexical_plan, stats, words, [], None, {}, access)
    planned = make(None)
    assert planned.kept == tuple(words)
    plan, statements = app._fitted(planned, {1: ns_ids}, build, make, None)
    assert len(build.built) == 2 and not app._sizes(statements[1]).passed()
    kept: list[int] = []
    for w in planned.kept:
        if not app._sizes(build(1, postings.unpaired(planned, {*kept, w}))).passed():
            kept.append(w)
    assert plan.kept == tuple(kept) and plan.bound == "value"
    # A word that did not fit comes before others that do.
    first = next(i for i, w in enumerate(words) if w not in kept)
    assert 0 < first and any(w in kept for w in words[first:])


@pytest.mark.parametrize(("namespaces", "ranges"), [(1, 64), (60, 8), (WIDEST, 64), (WIDEST, 128)])
def test_what_the_search_counts_a_word_adds_is_never_short_of_the_statement_built(
    monkeypatch: pytest.MonkeyPatch, namespaces: int, ranges: int
) -> None:
    # A query of 80 words, each cut in four namespaces of five and read to a limit in the
    # fifth, beside a definition's names read whole in each (`widest_stats`). For sets of
    # its words, the statement of every word less what its words add (`store.words_part`)
    # and what the set's words add counted from their reads (`store.WordSizes`) are no less
    # than the set's statement measures: its fields and values are those it binds but for
    # the definition's names, held at their size with every word, and the terms of the
    # ranges a term's cut reads are split into short of the setting's.
    monkeypatch.setattr(settings, "knowledge_content_lexical_cut_ranges", ranges)
    ns_ids = list(range(NS, NS + namespaces))
    query, names = widest_query(80), widest_names(20)
    stats, access = widest_stats(ns_ids, query, names), widest_scope(frozenset({ANA}), ns_ids)
    make, leg = widest_plan(stats, query, names, access)
    planned = make(None)
    vector = np.ones(DIM, np.float32)

    def statement(words: Collection[int]) -> Any:
        return widest_statement(ORG, access, postings.unpaired(planned, words), leg, vector)

    _, params, _ = every = statement(planned.kept)
    measured = app._sizes(every)
    rest = measured.less(store.words_part(ns_ids, params, measured))
    reads: dict[int, list[TermRead]] = collections.defaultdict(list)
    for r in planned.word_reads:
        reads[r.term].append(r)
    held = {"x_names", "x_sought", "x_run_term"}
    for share in (0.1, 0.5, 0.9, 1.0):
        chosen = set(planned.kept[: max(1, int(share * len(planned.kept)))])
        sizes = store.WordSizes(ns_ids, planned.summed.idfs, leg)
        counts = sizes.bare()
        for w in planned.kept:
            if w in chosen:
                counts = sizes.grown(counts, sizes.part(reads[w]))
        found, got = rest.plus(sizes.sizes(counts)), app._sizes(statement(chosen))
        assert found.fields == got.fields and found.text >= got.text
        assert all(found.values[k] == v for k, v in got.values.items() if k not in held)
        assert all(found.values[k] >= v for k, v in got.values.items())


def test_a_statement_past_a_limit_the_count_missed_drops_the_commonest_words_until_it_fits(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 40 words cut and 40 read to a limit in each of 60 namespaces (`cut_everywhere`), whose
    # reads to a limit pass a value's bound, with what the search counts a word adds patched
    # to nothing: it keeps every word, then drops the commonest kept until the statement it
    # builds fits.
    ns_ids = list(range(NS, NS + 60))
    stats, words = cut_everywhere(ns_ids)
    access = widest_scope(frozenset({ANA}), ns_ids)
    build = _Statements(ns_ids, access)
    make = functools.partial(app._lexical_plan, stats, words, [], None, {}, access)
    planned = make(None)
    assert planned.dropped == 0
    monkeypatch.setattr(store.WordSizes, "sizes", lambda self, counts: store.Sizes(0, 0, {}))
    plan, statements = app._fitted(planned, {1: ns_ids}, build, make, None)
    count = len(plan.kept)
    assert not app._sizes(statements[1]).passed() and plan.bound == "value"
    assert plan.kept == planned.kept[:count] and plan.dropped == 80 - count > 0
    assert app._sizes(build(1, postings.unpaired(planned, planned.kept[: count + 1]))).passed()


def test_a_shard_that_cannot_hold_the_lexical_leg_is_lost_once_the_others_read_words(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Shard 1 holds one namespace and shard 2 200, with the text's limit just past shard 2's
    # statement with no word read: beside the lexical leg it passes the limit whatever the
    # words, so it is sent none, and shard 1 reads every word. Alone, shard 2 reads none and
    # is sent its statement with no word read.
    one, many = [NS], list(range(NS + 1, NS + 201))
    words = _words("word", 5)
    whole = TermStats(1, ((0, 0, 10),))
    held = {t: dict.fromkeys([*one, *many], whole) for t in words}
    slices = {(NS, 1): 100, **{(ns, 2): 100 for ns in many}}
    access = widest_scope(frozenset({ANA}), [*one, *many])
    shards = {1: one, 2: many}

    def build(shard: int, plan: postings.LexicalPlan) -> Any:
        return store.candidate_sql(
            ORG, shards[shard], [], {}, access, plan.reads, plan.summed.idfs, 10.0, keep=10,
            lexical=1600, coarse=8,
        )  # fmt: skip

    def planner(namespaces: Sequence[int]) -> Planner:
        mine = {s: n for s, n in slices.items() if s[0] in namespaces}
        stats = ScopeStats(10**5, 10**7, held, tuple(namespaces), mine)
        return functools.partial(app._lexical_plan, stats, words, [], None, {}, access)

    make = planner([*one, *many])
    planned = make(None)
    bare = build(2, postings.unpaired(planned, ()))
    monkeypatch.setattr(store, "_TEXT_BYTES", len(bare[0]) + 1)
    plan, statements = app._fitted(planned, shards, build, make, None)
    assert list(statements) == [1] and plan.kept == planned.kept == tuple(words)
    assert not app._sizes(statements[1]).passed()
    make = planner(many)
    plan, statements = app._fitted(make(None), {2: many}, build, make, None)
    assert statements == {2: bare} and not plan.reads
    assert (plan.dropped, plan.bound) == (5, "text")


def test_a_glossary_statement_of_a_long_query_keeps_each_value_in_bounds() -> None:
    # 6,500 words in one namespace, each read whole, the later ones the commoner: one
    # condition, which the syntax budget holds whatever the words, so the arrays of the
    # words the statement reads bind it.
    ns_ids = [NS]
    query, names = widest_query(6500), widest_names(8)
    terms = content_bm25.query_terms(query)
    held = {t: {NS: TermStats(1 + i // 100, ((0, 0, 10),))} for i, t in enumerate(terms)}
    one = {NS: TermStats(1, ((0, 0, 10),))}
    held |= {t: one for name in names for t in content_glossary.name_terms(name)}
    stats = ScopeStats(10**8, 10**9, held, (NS,), _slices(ns_ids))
    access = widest_scope(frozenset({ANA}), ns_ids)
    make, leg = widest_plan(stats, query, names, access)
    assert make(None).dropped == 0
    plan, (sql, params, run_with) = fitted(ORG, access, make, leg, np.ones(DIM, np.float32))
    assert plan.bound == "value" and widest_value(params) <= ch_params.FIELD_BYTES
    # The query's words the names alone must not hold are those the shard reads, so that
    # array stays within the bound beside the others, and most words are kept.
    read = {r.term for r in plan.reads}
    assert set(params["x_plain"]) == read & set(leg.plain) and len(read) > 2000


def test_a_value_the_builder_adds_is_measured_on_the_statement_it_builds(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # A query of 1,000 words over one namespace, which its statement holds whole, built with
    # one more array of four elements a word read: the search measures what the builder
    # binds, with no constant of its own to change.
    monkeypatch.setattr(settings, "knowledge_content_lexical_pair_reads", pair_reads_cap())
    ns_ids = [NS]
    query, names = widest_query(1000), widest_names(100)
    stats, access = widest_stats(ns_ids, query, names), widest_scope(frozenset({ANA}), ns_ids)
    make, leg = widest_plan(stats, query, names, access)
    vector = np.ones(DIM, np.float32)
    plain, _ = fitted(ORG, access, make, leg, vector)
    build = store.candidate_sql

    def more(*args: Any, **kw: Any) -> Any:
        sql, params, run_with = build(*args, **kw)
        params["x_more"] = [r.term for r in args[5]] * 4
        return sql, params, run_with

    monkeypatch.setattr(store, "candidate_sql", more)
    plan, (_, params, _) = fitted(ORG, access, make, leg, vector)
    assert plain.dropped == 0 < plan.dropped and plan.bound == "value"
    assert widest_value(params) <= ch_params.FIELD_BYTES


# The statements the model is checked at, as the search sends them: (namespaces, cut ranges,
# pair reads, query words, whether the plan drops words). A long query cuts more words than
# the ranges, a range a word: over one namespace its commonest pass the syntax budget, over
# more the values of their cut reads pass their bound first. A short query's cut reads
# share the ranges and leave the pair reads room, but over 240 namespaces at the cap's
# ranges the budget holds its rarest word alone.
GRID = [
    (1, 64, 0, 1200, True),
    (60, 64, 0, 600, True),
    (120, 64, 0, 450, True),
    (WIDEST, 64, 0, 300, True),
    (1, 64, 12, 40, False),
    (60, 128, 0, 5, False),
    (120, 128, 12, 5, False),
    (WIDEST, 64, 12, 5, False),
    (WIDEST, 128, 0, 5, True),
    (WIDEST, 128, 12, 5, True),
]


@needs_ch
@pytest.mark.parametrize(("namespaces", "ranges", "pair_reads", "words", "drops"), GRID)
async def test_the_statement_model_counts_no_fewer_nodes_than_clickhouse(
    monkeypatch: pytest.MonkeyPatch,
    namespaces: int,
    ranges: int,
    pair_reads: int,
    words: int,
    drops: bool,
) -> None:
    # Each query word cut in four namespaces of five and read to a limit in the fifth,
    # beside a definition's names read whole in each, a copy source withheld in each.
    monkeypatch.setattr(settings, "knowledge_content_lexical_cut_ranges", ranges)
    monkeypatch.setattr(settings, "knowledge_content_lexical_pair_reads", pair_reads)
    ns_ids = list(range(NS, NS + namespaces))
    query, names = widest_query(words), widest_names(8)
    stats, access = widest_stats(ns_ids, query, names), widest_scope(frozenset({ANA}), ns_ids)
    make, leg = widest_plan(stats, query, names, access)
    plan, (sql, params, _) = fitted(ORG, access, make, leg, np.ones(DIM, np.float32))
    # Every part the model counts is in the statement: cut reads, reads to a limit, words
    # read whole and the pair reads the point names.
    whole = any(r.limit is None and r.level is None for r in plan.reads)
    assert plan.cut and any(r.limit for r in plan.reads) and whole
    assert bool(plan.pair_reads) == (pair_reads > 0) and bool(plan.dropped) == drops
    assert plan.bound in ("ast", "value", "")
    model = postings.statement_nodes(
        stats, plan.reads, plan.pair_reads, ranges=ranges, withholding=set(ns_ids)
    )[1]
    # The model's count of the syntax tree's nodes is at least the server's, which runs it
    # at that count and refuses it at one fewer.
    nodes = clickhouse_local.ast_elements(sql, params)
    assert nodes <= model <= postings.STATEMENT_NODES < MAX_AST_ELEMENTS
    with TemporaryDirectory(prefix="loom-statement-") as path:
        shard = SearchShard(Path(path))
        clickhouse_local.run(
            ["USE loom"], sql, params, path=shard.path, settings={"max_ast_elements": nodes}
        )
        with pytest.raises(AssertionError, match="TOO_BIG_AST"):
            clickhouse_local.run(
                ["USE loom"], sql, params, path=shard.path, settings={"max_ast_elements": nodes - 1}
            )


@needs_ch
@pytest.mark.parametrize("namespaces", [1, WIDEST, 320])
def test_the_model_of_a_statement_that_reads_no_word_counts_no_fewer_nodes_than_clickhouse(
    namespaces: int,
) -> None:
    # A plan that reads no word sends each shard its vector leg alone, here with a copy
    # source withheld in each namespace: the model counts no fewer nodes than the server,
    # and 320 namespaces stay within the budget, so the plan loses no shard.
    ns_ids = list(range(NS, NS + namespaces))
    access = widest_scope(frozenset({ANA}), ns_ids)
    stats = ScopeStats(10**8, 10**9, {}, tuple(ns_ids), _slices(ns_ids))
    plan = app._lexical_plan(stats, [], [], None, {}, access)
    sql, params, _ = widest_statement(ORG, access, plan, None, np.ones(DIM, np.float32))
    model = postings.statement_nodes(stats, [], [], ranges=64, withholding=set(ns_ids))[1]
    nodes = clickhouse_local.ast_elements(sql, params)
    assert nodes <= model <= postings.STATEMENT_NODES and not plan.lost


# -- completion -----------------------------------------------------------------------------


@needs_ch
async def test_completion_reads_chunk_terms_by_the_big_endian_posting_key(
    shard: SearchShard,
) -> None:
    first = bytes([0, 0, 0, 0, 0, 0, 1, 2]) + b"\xff" * 8
    other = bytes([2, 1, 0, 0, 0, 0, 0, 0]) + b"\x00" * 8
    rows = [
        {"org_id": ORG, "ns_id": NS, "doc_key": first, "content_version": 7, "chunk": 0,
         "terms": [ALPHA & 0xFFFFFFFF, BETA & 0xFFFFFFFF], "tfs": [2, 1], "chunk_length": 12},
        {"org_id": ORG, "ns_id": NS, "doc_key": other, "content_version": 8, "chunk": 1,
         "terms": [BETA & 0xFFFFFFFF], "tfs": [4], "chunk_length": 8},
    ]  # fmt: skip
    shard.insert("chunk_terms", rows)
    hits = [
        Hit(NS, postings.doc_key8(first), 7, 0, 1, 0, 0, 1.0),
        Hit(NS, postings.doc_key8(other), 8, 1, 1, 1, 9, 1.0),
        Hit(NS, postings.doc_key8(other), 8, 2, 1, 0, 0, 1.0),  # no row: erased
    ]
    client: Any = shard
    found = await store.completion(client, ORG, hits, "q2")
    assert sorted(bytes.fromhex(r["doc_key_hex"]) for r in found) == sorted([first, other])
    assert shard.sent[-1][1] == {**ch.SHARD_KEYED_READ, "query_id": "q2"}
    idfs = {ALPHA: 2.0, BETA: 1.0}
    by_key = {bytes.fromhex(r["doc_key_hex"]): r for r in found}
    done = domain.complete(
        hits[0], 3, first, by_key[first]["terms"], by_key[first]["tfs"], 12, idfs=idfs, avgdl=10.0
    )
    want = bm25.term(2.0, 2.0, dl=12, avgdl=10.0) + bm25.term(1.0, 1.0, dl=12, avgdl=10.0)
    assert done.score == pytest.approx(want) and done.key == (NS, first, 7, 0)
    hidden = domain.complete(hits[1], 3, other, [BETA & 0xFFFFFFFF], [4], 8, idfs=idfs, avgdl=10.0)
    assert (hidden.hidden, hidden.hidden_passage) == (True, 9)
    assert await store.completion(client, ORG, []) == []


async def test_completion_and_the_final_order_take_the_words_idfs_alone_with_pairs(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _Search(monkeypatch, [_entry("docs", NS, 1)])
    terms, pairs = content_bm25.query_terms("alpha beta"), content_bm25.query_pairs("alpha beta")
    # Lists past any target: each word's read is cut, so the pair is read.
    scope = _terms(terms, {NS: 1 << 40})
    with_pairs = content_bm25.lexical_plan(scope, terms, {NS: 1.0}, pairs)
    without = content_bm25.lexical_plan(scope, terms, {NS: 1.0})
    assert with_pairs.pair_reads and with_pairs.summed == without.summed
    # Three candidates' chunk_terms rows: one holds a term whose low 32 bits are the pair's,
    # which no query word takes.
    keys = [bytes([d]) + bytes(15) for d in (1, 2, 3)]
    held = [[ALPHA, BETA], [ALPHA, PAIR], [BETA]]
    counts = [[1, 1], [3, 9], [2]]

    async def completion(client: Any, org_id: int, hits: Any, query_id: str) -> list[Any]:
        return [
            {"ns_id": NS, "doc_key_hex": k.hex(), "content_version": 7, "chunk": 0,
             "terms": [t & 0xFFFFFFFF for t in ts], "tfs": tfs, "chunk_length": 10}
            for k, ts, tfs in zip(keys, held, counts, strict=True)
        ]  # fmt: skip

    monkeypatch.setattr(store, "completion", completion)
    hits = [(1, Hit(NS, postings.doc_key8(k), 7, 0, 1, 0, 0, 1.0)) for k in keys]
    until = time.monotonic() + 5
    done = await app._complete(ORG, hits, with_pairs, app._Lost(), until)
    assert done == await app._complete(ORG, hits, without, app._Lost(), until)
    # The order BM25 over the words gives: the pair's count adds nothing.
    idfs, avgdl = without.summed.idfs, without.summed.avgdl

    def score(tfs: dict[int, int]) -> float:
        return sum(bm25.term(float(n), idfs[t], dl=10, avgdl=avgdl) for t, n in tfs.items())

    want = [score({ALPHA: 1, BETA: 1}), score({ALPHA: 3}), score({BETA: 2})]
    assert [c.score for c in done] == pytest.approx(want)
    assert [c.key[1] for c in sorted(done, key=lambda c: -c.score)] == [keys[0], keys[1], keys[2]]


# -- the page -------------------------------------------------------------------------------


def _head(doc: int, *, group: bytes = G_ANA, version: int = 1, **columns: Any) -> dict[str, Any]:
    return {
        "org_id": ORG,
        "ns_id": NS,
        "doc_key": _doc(doc),
        "content_version": 100 + doc,
        "head_version": version,
        "state": "live",
        "org": "acme",
        "namespace": "docs",
        "writer_bucket": 0,
        "source_uri": f"doc://{doc}",
        "access_group": group,
        "title": f"doc {doc}",
        "wrapped_key": b"k" * 40,
        # Every row names each column: an insert takes the first row's.
        "user_id": "-",
        "tags": [],
        "hidden_visible": [],
        **columns,
    }


def _segment(doc: int, chunk: int, start: int, end: int, *, count: int = 2) -> dict[str, Any]:
    return {
        "org_id": ORG,
        "ns_id": NS,
        "doc_key": _doc(doc),
        "content_version": 100 + doc,
        "chunk": chunk,
        "org": "acme",
        "namespace": "docs",
        "enc": f"sealed {doc}.{chunk}".encode(),
        "window_start": start,
        "window_end": end,
        "text_end": end,
        "chunk_count": count,
    }


def _page_key(doc: int, *, chunk: int = 0, wanted: bool = True, **kw: Any) -> PageKey:
    return PageKey(
        (NS, _doc(doc), 100 + doc, chunk), kw.get("hidden", False), kw.get("passage", 0), wanted
    )


@needs_ch
async def test_the_page_passes_only_live_readable_shown_and_kept_heads_and_reads_their_segments(
    shard: SearchShard,
) -> None:
    member = {
        "org_id": ORG,
        "ns_id": NS,
        "source_id": NIL_SOURCE,
        "org": "acme",
        "namespace": "docs",
    }
    shard.insert(
        "access_members",
        [{**member, "access_group": G_ANA, "principal": ANA}, {**member, "access_group": G_BOB, "principal": BOB}],
    )  # fmt: skip
    shard.insert(
        "heads",
        [
            _head(1),
            _head(2),
            _head(2, version=2, state="erased"),
            _head(3, group=G_BOB),
            _head(4, hidden_visible=[5]),
            _head(5, user_id="u1"),
            _head(6, tags=["secret"]),
            _head(7),
            _head(8, hidden_visible=[5]),
        ],
    )
    # Doc 1's chunk 0 window reaches into chunk 1; doc 7 is the margin's.
    shard.insert(
        "segments",
        [
            _segment(1, 0, 0, 15),
            _segment(1, 1, 10, 20),
            _segment(7, 0, 0, 5, count=1),
            _segment(8, 0, 0, 5, count=1),
        ],
    )
    keys = [
        _page_key(1),
        _page_key(2),
        _page_key(3),
        _page_key(4, hidden=True, passage=6),
        _page_key(5),
        _page_key(6),
        _page_key(7, wanted=False),
        _page_key(8, hidden=True, passage=5),
    ]
    client: Any = shard

    async def passed(check: HeadCheck, terms: HeadTerms | None = None) -> dict[int, Any]:
        sql, params = store.page_sql(ORG, keys, _scope(ANA, terms=terms), check)
        rows = await store.page(client, sql, params, "q3")
        return {int.from_bytes(bytes.fromhex(r["doc_key_hex"]), "big"): r for r in rows}

    found = await passed(HeadCheck())
    # A hidden chunk passes where its head shows its passage: doc 8's, not doc 4's.
    assert sorted(found) == [1, 5, 6, 7, 8]
    assert shard.sent[-1][1] == {**ch.SHARD_KEYED_READ, "query_id": "q3"}
    assert [s[0] for s in found[1]["segments"]] == [0, 1] and not found[7]["segments"]
    assert [s[0] for s in found[8]["segments"]] == [0]
    assert found[1]["title"] == "doc 1" and found[1]["wrapped_key"] == (b"k" * 40).hex().upper()
    # A hidden chunk passes with `include_hidden`, a shared-only read keeps shared heads,
    # and a withheld tag leaves its head out.
    assert 4 in await passed(HeadCheck(include_hidden=True))
    assert sorted(await passed(HeadCheck(shared_only=True))) == [1, 6, 7, 8]
    assert sorted(await passed(HeadCheck(), HeadTerms(tags=frozenset({"secret"})))) == [1, 5, 7, 8]
    # Main's label scope: a scope of the head's namespace keeps it, one of another refuses.
    assert sorted(await passed(HeadCheck(labels=LabelScope(targets=("docs",))))) == [1, 5, 6, 7, 8]
    assert await passed(HeadCheck(labels=LabelScope(targets=("other",)))) == {}
    # The margin's replacement reads its segments in a statement of their own.
    sql, params = store.segments_sql(ORG, [_page_key(7)])
    assert sql.startswith(store.SEGMENTS)
    [row] = await store.page(client, sql, params)
    assert [s[0] for s in row["segments"]] == [0]


def _key(n: int) -> bytes:
    """A document key whose posting key is `n`."""
    return n.to_bytes(8, "big") + bytes(8)


@needs_ch
async def test_a_filtered_statement_ranks_only_the_documents_whose_newest_head_passes(
    shard: SearchShard, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A shard first reads the documents whose newest landed head is live and passes the
    search's filters: its tags as written, its format, its session, its class, its address,
    its write time, its date, and its creation. At most `FILTER_EXACT_KEYS` of them, both
    legs score every chunk of theirs by key, the vector leg by int8 and the lexical leg
    every query term with no cut; past it, each leg reads its widened plan and keeps the
    rows of documents that pass."""
    rng = np.random.default_rng(5)
    vectors = rng.normal(size=(6, DIM)).astype(np.float32)
    shard.insert(
        "vector_codes",
        [
            vector_codes.code_row(
                ORG,
                NS,
                vl.ChunkVector(_key(n), 100 + n, 0, "m", int8_of(v).values),
                list_=0,
                group_index=1,
            )
            for n, v in enumerate(vectors, start=1)
        ],
    )
    shard.insert(
        "vectors",
        [
            {"org_id": ORG, "ns_id": NS, "doc_key": _key(n), "content_version": 100 + n,
             "chunk": 0, "model": "m", "vector": [int(x) for x in int8_of(v).values],
             "scale": int8_of(v).scale}
            for n, v in enumerate(vectors, start=1)
        ],
    )  # fmt: skip
    _wide(shard, [1], 6)
    _insert(shard, "postings", [_posting(ALPHA, n) for n in range(1, 7)])
    low = ALPHA & 0xFFFFFFFF
    shard.insert(
        "chunk_terms",
        [
            {"org_id": ORG, "ns_id": NS, "doc_key": _key(n), "content_version": 100 + n,
             "chunk": 0, "terms": [low], "tfs": [1], "chunk_length": 10}
            for n in range(1, 7)
        ],
    )  # fmt: skip
    shard.insert("segments", [{**_segment(n, 0, 0, 10), "doc_key": _key(n)} for n in range(1, 7)])
    jan = datetime(2026, 1, 1)

    def head(n: int, **columns: Any) -> dict[str, Any]:
        return {
            **_head(n, source_uri=f"doc://{'a' if n < 4 else 'b'}/{n}"),
            "doc_key": _key(n),
            "tags": ["Even"] if n % 2 == 0 else [],
            "format": "md" if n < 4 else "html",
            "session_id": f"s{n % 3}",
            "source_class": "derived" if n == 1 else "asserted",
            "ingested_at": jan + timedelta(days=n),
            "dated_at": jan + timedelta(days=10 * n),
            "created_at": jan + timedelta(days=n) if n in (2, 3) else None,
            "source_kind": "meeting" if n == 3 else "",
            **columns,
        }

    # Doc 6's newest head deleted it: no filter brings it back.
    shard.insert("heads", [head(n) for n in range(1, 7)])
    shard.insert("heads", [head(6, head_version=2, state="deleted")])
    member = {"org_id": ORG, "ns_id": NS, "source_id": NIL_SOURCE, "org": "acme"}
    shard.insert(
        "access_members", [{**member, "namespace": "docs", "access_group": G_ANA, "principal": ANA}]
    )
    queries = {"m": vector_codes.leg_query(rng.normal(size=DIM).astype(np.float32))}
    client: Any = shard

    async def narrowed(f: store.SearchFilter) -> store.Narrowed:
        return await store.narrowed(client, ORG, [NS], _scope(ANA), HeadCheck(filters=f))

    async def statement(n: store.Narrowed) -> ShardAnswer:
        sql, params, run_with = store.candidate_sql(
            ORG,
            [NS],
            [Slice(NS, "m", 0)],
            queries,
            _scope(ANA),
            [TermRead(NS, ALPHA)],
            {ALPHA: 1.0},
            10.0,
            keep=10,
            lexical=10,
            coarse=64,
            narrowed=n,
        )
        sent = {**store.candidate_settings(threads=4, min_rows=1000, query_id="q"), **run_with}
        return await store.candidates(client, 1, ORG, sql, params, sent)

    async def kept(f: store.SearchFilter) -> tuple[list[int], list[int]]:
        n = await narrowed(f)
        assert n.exact is not None
        found = await statement(n)
        assert not found.vector
        vector = sorted(postings.doc_key8(r.candidate.doc_key) for r in found.scored)
        return vector, sorted(h.doc_key8 for h in found.lexical)

    def both(*docs: int) -> tuple[list[int], list[int]]:
        return list(docs), list(docs)

    even = TagFilter(("Even",), "exact_any")
    assert await kept(store.SearchFilter(tags=even)) == both(2, 4)
    # The filter's scan is a statement of its own, bounded alone, with no access term; the
    # head check of what it found reads by key.
    (scan, scanned), (check, checked) = shard.sent[-3], shard.sent[-2]
    assert scanned == {
        **ch.SHARD_SCAN_READ,
        "max_rows_to_read": store.FILTER_SCAN_ROWS,
        "read_overflow_mode": "throw",
    }
    assert scan.startswith(store.KEPT) and "access_members" not in scan
    assert check.startswith(store.EXACT) and "access_members" in check
    assert checked == ch.SHARD_KEYED_READ
    assert await kept(store.SearchFilter(tags=TagFilter(("even",), "exact_any"))) == both()
    assert await kept(store.SearchFilter(tags=TagFilter((), "exact_any", ("Even",)))) == both(
        1, 3, 5
    )
    assert await kept(store.SearchFilter(tags=even, formats=("md",))) == both(2)
    assert await kept(store.SearchFilter(prefixes=("doc://b/", ""))) == both(4, 5)
    assert await kept(store.SearchFilter(sessions=("s1",))) == both(1, 4)
    assert await kept(store.SearchFilter(classes=("derived",))) == both(1)
    assert await kept(store.SearchFilter(written_since=jan + timedelta(days=4))) == both(4, 5)
    dated = DateRange(jan + timedelta(days=20), jan + timedelta(days=40))
    assert await kept(store.SearchFilter(dated=dated)) == both(2, 3, 4)
    # A meeting is dated by its creation: doc 3 was created on day 3.
    by_creation = store.SearchFilter(dated=dated, created_kinds=("meeting",))
    assert await kept(by_creation) == both(2, 4)
    # Created inside a range: a document that records no creation is left out.
    created = DateRange(jan, jan + timedelta(days=2))
    assert await kept(store.SearchFilter(created=created)) == both(2)
    # An exact document's chunk scores as rescoring scores it.
    found = await statement(await narrowed(store.SearchFilter(classes=("derived",))))
    [scored] = found.scored
    want = float(
        np.dot(int8_of(vectors[0]).values, queries["m"].vector) * int8_of(vectors[0]).scale
    )
    assert scored.score == pytest.approx(want, rel=1e-4)
    # A lexical leg whose plan reads no word, every one past the df-share cap, still reads
    # every query word of the exact documents.
    n = await narrowed(store.SearchFilter(tags=even))
    sql, params, _ = store.candidate_sql(
        ORG,
        [NS],
        [],
        {},
        _scope(ANA),
        [],
        {ALPHA: 1.0},
        10.0,
        keep=10,
        lexical=10,
        coarse=64,
        narrowed=n,
    )
    sent = store.candidate_settings(threads=4, min_rows=1000, query_id="q")
    found = await store.candidates(client, 1, ORG, sql, params, sent)
    assert sorted(h.doc_key8 for h in found.lexical) == [2, 4]
    # Past the exact bound, the share of a sample that passes widens each leg's read. While
    # the scan finds every passing document, each scan keeps their keys alone before its
    # limit: doc 6's older head row passed, so it stays a candidate the page refuses.
    monkeypatch.setattr(store, "FILTER_EXACT_KEYS", 1)
    passing = await narrowed(store.SearchFilter(tags=even))
    assert (passing.exact, passing.shares, passing.unscanned) == (None, {NS: 0.4}, False)
    assert sorted(postings.doc_key8(doc) for _, doc in passing.passing or ()) == [2, 4, 6]
    found = await statement(passing)
    assert sorted(postings.doc_key8(c.doc_key) for c in found.vector) == [2, 4, 6]
    assert sorted(h.doc_key8 for h in found.lexical) == [2, 4, 6] and not found.scored
    # Each leg keeps its own depth: no row outside the passing documents takes its place.
    sql, params, _ = store.candidate_sql(
        ORG,
        [NS],
        [Slice(NS, "m", 0)],
        queries,
        _scope(ANA),
        [TermRead(NS, ALPHA)],
        {ALPHA: 1.0},
        10.0,
        keep=3,
        lexical=3,
        coarse=64,
        narrowed=passing,
    )
    assert (params["keep"], params["x_keep"], "x_vkeep" in params) == (3, 3, False)
    # Past the documents the scan returns, each leg keeps the rows of documents whose newest
    # head passes, of its plan read widened.
    monkeypatch.setattr(store, "FILTER_SCAN_KEYS", 1)
    wide = await narrowed(store.SearchFilter(tags=even))
    assert (wide.exact, wide.passing, wide.shares, wide.widen, wide.unscanned) == (
        None,
        None,
        {NS: 0.4},
        3,
        False,
    )
    found = await statement(wide)
    assert sorted(postings.doc_key8(c.doc_key) for c in found.vector) == [2, 4]
    assert sorted(h.doc_key8 for h in found.lexical) == [2, 4] and not found.scored
    # A pair read keeps the same documents, its IDF bounded by its rarer word's for exact
    # ones; beta has no posting, so the pair's rows alone are found.
    _insert(shard, "pair_postings", [_posting(PAIR, n) for n in range(1, 7)])

    async def paired(n: store.Narrowed | None) -> list[int]:
        sql, params, _ = store.candidate_sql(
            ORG,
            [NS],
            [],
            {},
            _scope(ANA),
            [TermRead(NS, BETA)],
            {BETA: 1.0},
            10.0,
            keep=10,
            lexical=10,
            coarse=64,
            pair_reads=[PairRead(NS, PAIR, 10)],
            rarer_idfs={PAIR: 1.0},
            n=6,
            pair_chunks={PAIR: 6},
            narrowed=n,
        )
        settings_ = store.candidate_settings(threads=4, min_rows=1000, query_id="q")
        found = await store.candidates(client, 1, ORG, sql, params, settings_)
        return sorted(h.doc_key8 for h in found.lexical)

    assert await paired(None) == [1, 2, 3, 4, 5, 6]
    monkeypatch.undo()
    exact = await narrowed(store.SearchFilter(tags=even))
    assert exact.exact is not None and await paired(exact) == [2, 4]
    assert await paired(passing) == [2, 4, 6]
    assert await paired(wide) == [2, 4]


@needs_ch
async def test_a_filters_scan_reads_through_the_skip_indexes_and_its_check_reads_heads_once(
    shard: SearchShard, tmp_path: Path
) -> None:
    """A session or tag filter is compared as its column is stored, so its bloom filter
    serves the scan; a session compared through `toString` reads every granule. The head
    check of the documents found reads the heads once, into a scalar, whatever its terms
    name them."""
    member = {"org_id": ORG, "ns_id": NS, "source_id": NIL_SOURCE, "org": "acme"}
    shard.insert(
        "access_members", [{**member, "namespace": "docs", "access_group": G_ANA, "principal": ANA}]
    )
    shard.insert("heads", [_head(n, session_id=f"s{n}", tags=[f"t{n}"]) for n in range(1, 4)])
    for f, index in (
        (store.SearchFilter(sessions=("s2",)), "session_bloom"),
        (store.SearchFilter(tags=TagFilter(("t2",), "exact_any")), "tags_bloom"),
    ):
        sql, params = store.kept_sql(ORG, [NS], f)
        plan = clickhouse_local.run(
            ["USE loom"], f"EXPLAIN indexes = 1 {sql}", params, path=shard.path
        )
        assert index in " ".join(str(r["explain"]) for r in plan)
    keys = [(NS, _doc(1)), (NS, _doc(2))]
    check = HeadCheck(filters=store.SearchFilter(sessions=("s1", "s2")))
    sql, params = store.exact_sql(ORG, keys, _scope(ANA), check)
    config = tmp_path / "query_log.xml"
    config.write_text(_QUERY_LOG)
    [row] = clickhouse_local.run(
        ["USE loom", f"{sql} FORMAT Null", "SYSTEM FLUSH LOGS"],
        "SELECT ProfileEvents['SelectedParts'] AS parts, "
        "ProfileEvents['ScalarSubqueriesCacheMiss'] AS scalars FROM system.query_log "
        "WHERE type = 'QueryFinish' AND query_kind = 'Select'",
        params,
        path=shard.path,
        settings={"log_queries": 1},
        config=config,
    )
    # The heads and the access members, one part each, each read once.
    assert (int(row["parts"]), int(row["scalars"])) == (2, 1)


@needs_ch
async def test_a_shard_measures_each_namespaces_share_and_names_a_refused_scan(
    shard: SearchShard, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Past the exact bound, each namespace's own sample measures the share that passes:
    one namespace's share is not another's. A scan cut at its limit, or one its row bound
    refuses, reads the same samples and keeps no passing documents; a refused one is named
    as refused."""
    other = NS + 1
    tagged = TagFilter(("kb",), "exact_any")
    shard.insert("heads", [_head(n, tags=["kb"]) for n in range(1, 5)])
    shard.insert(
        "heads",
        [{**_head(n, tags=["kb"] if n == 5 else []), "ns_id": other} for n in range(5, 9)],
    )
    client: Any = shard
    check = HeadCheck(filters=store.SearchFilter(tags=tagged))

    async def narrowed() -> store.Narrowed:
        return await store.narrowed(client, ORG, [NS, other], _scope(ANA), check, query_id="q")

    # A scan cut at its limit found some of the passing documents alone: none is exact.
    monkeypatch.setattr(store, "FILTER_SCAN_KEYS", 1)
    cut = await narrowed()
    assert (cut.exact, cut.passing, cut.shares) == (None, None, {NS: 1.0, other: 0.25})
    monkeypatch.undo()
    monkeypatch.setattr(store, "FILTER_EXACT_KEYS", 1)
    wide = await narrowed()
    assert (wide.exact, wide.shares, wide.widen, wide.unscanned) == (
        None,
        {NS: 1.0, other: 0.25},
        4,
        False,
    )
    assert shard.sent[-1][1] == {
        **ch.SHARD_KEYED_READ,
        "optimize_aggregation_in_order": 1,
        "max_block_size": store.FILTER_SAMPLE,
        "read_in_order_use_buffering": 0,
        "query_id": "q",
    }
    assert len(wide.passing or ()) == 5
    monkeypatch.setattr(store, "FILTER_SCAN_ROWS", 1)
    refused = await narrowed()
    assert (refused.exact, refused.passing, refused.shares, refused.unscanned) == (
        None,
        None,
        wide.shares,
        True,
    )


def test_a_filter_with_no_term_is_none() -> None:
    assert not store.SearchFilter()
    assert not store.SearchFilter(prefixes=("",))
    assert store.SearchFilter(formats=("md",))


def test_an_unfiltered_search_builds_the_statements_it_built_before_filters() -> None:
    snapshot = json.loads(_unfiltered_statements.SNAPSHOT.read_text())
    assert _unfiltered_statements.rendered() == snapshot


@needs_ch
async def test_the_page_checks_a_searchs_filters_on_the_head_it_serves(
    shard: SearchShard,
) -> None:
    """A candidate read at a head that passed the filters is left out when the head the
    page serves no longer passes them."""
    member = {"org_id": ORG, "ns_id": NS, "source_id": NIL_SOURCE, "org": "acme"}
    shard.insert(
        "access_members", [{**member, "namespace": "docs", "access_group": G_ANA, "principal": ANA}]
    )
    extra = {"format": "md", "session_id": "s1", "ingested_at": datetime(2026, 1, 5)}
    extra |= {"dated_at": datetime(2026, 1, 5), "created_at": None, "source_kind": ""}
    shard.insert("heads", [_head(1, **extra), _head(2, **{**extra, "format": "html"})])
    client: Any = shard
    keys = [_page_key(1), _page_key(2)]

    async def passed(f: store.SearchFilter) -> list[int]:
        sql, params = store.page_sql(ORG, keys, _scope(ANA), HeadCheck(filters=f))
        rows = await store.page(client, sql, params, "q")
        return sorted(int.from_bytes(bytes.fromhex(r["doc_key_hex"]), "big") for r in rows)

    assert await passed(store.SearchFilter()) == [1, 2]
    assert await passed(store.SearchFilter(formats=("md",))) == [1]
    assert await passed(store.SearchFilter(sessions=("s2",))) == []
    assert await passed(store.SearchFilter(created=DateRange(since=datetime(2026, 1, 1)))) == []


@needs_ch
async def test_the_page_reads_each_table_once(shard: SearchShard, tmp_path: Path) -> None:
    """The heads, the segments and the access members, one part each, are each read once:
    the heads in one scalar subquery, which runs once, though the check names them at each
    of its terms."""
    member = {"org_id": ORG, "ns_id": NS, "source_id": NIL_SOURCE, "org": "acme"}
    shard.insert(
        "access_members",
        [{**member, "namespace": "docs", "access_group": G_ANA, "principal": ANA}],
    )
    shard.insert("heads", [_head(1), _head(2), _head(7)])
    shard.insert(
        "segments",
        [_segment(1, 0, 0, 15), _segment(1, 1, 10, 20), _segment(7, 0, 0, 5, count=1)],
    )
    keys = [_page_key(1), _page_key(2), _page_key(7, wanted=False)]
    sql, params = store.page_sql(ORG, keys, _scope(ANA), HeadCheck())
    config = tmp_path / "query_log.xml"
    config.write_text(_QUERY_LOG)
    [row] = clickhouse_local.run(
        ["USE loom", f"{sql} FORMAT Null", "SYSTEM FLUSH LOGS"],
        "SELECT ProfileEvents['SelectedParts'] AS parts, "
        "ProfileEvents['ScalarSubqueriesCacheMiss'] AS scalars FROM system.query_log "
        "WHERE type = 'QueryFinish' AND query_kind = 'Select'",
        params,
        path=shard.path,
        settings={"log_queries": 1},
        config=config,
    )
    assert (int(row["parts"]), int(row["scalars"])) == (3, 1)


# -- C, fusion and the page's walk ----------------------------------------------------------


def test_c_is_the_completion_count_of_the_scopes_class() -> None:
    one = settings.knowledge_content_lexical_completion_one_namespace
    more = settings.knowledge_content_lexical_completion_more_namespaces
    assert (one, more) == (800, 1600)
    assert domain.completion_count(1, one=one, more=more) == 800
    assert domain.completion_count(5, one=one, more=more) == 1600


def test_the_shards_lexical_candidates_merge_once_a_chunk_best_first_ties_by_key() -> None:
    def hit(doc: int, score: float, group: int = 1) -> Hit:
        return Hit(NS, doc, 100 + doc, 0, group, 0, 0, score)

    merged = domain.by_read_score(
        [(2, hit(5, 1.0)), (1, hit(3, 2.0)), (1, hit(3, 2.0, group=4)), (2, hit(1, 1.0))]
    )
    assert [(shard, h.doc_key8) for shard, h in merged] == [(1, 3), (2, 1), (2, 5)]


def _ranked(n: int, score: float) -> Ranked:
    return Ranked(1, (NS, _doc(n), 100 + n, 0), score, False, 0)


def test_fusion_reads_a_fixed_depth_of_each_leg_and_breaks_ties_by_key() -> None:
    vector = [_ranked(n, 1.0 - n / 1000) for n in range(150)]
    lexical = [_ranked(n, 5.0) for n in range(200, 260)] + [_ranked(0, 9.0)]
    weights = {"semantic": 1.0, "lexical": 0.5}
    fused = domain.fuse(vector[:120], lexical, depth=100, k=60.0, weights=weights)
    # Another rescoring round rescored more: the list keeps its length.
    again = domain.fuse(vector, lexical, depth=100, k=60.0, weights=weights)
    assert len(fused) == len(again) == 100 + 60
    top = fused[0]
    assert top.key == (NS, _doc(0), 100, 0) and (top.vector_rank, top.lexical_rank) == (1, 1)
    assert top.score == pytest.approx(1.0 / 61 + 0.5 / 61)
    # The tied lexical rows rank, and fuse, in key order.
    tied = [f.key[1] for f in fused if f.vector_rank is None]
    assert tied == sorted(tied) and len(tied) == 60
    # A lexical row scoring 0 holds no rank.
    zero = domain.fuse([], [_ranked(1, 0.0)], depth=100, k=60.0, weights=weights)
    assert zero == []


def _fused(n: int) -> Fused:
    return Fused(1, (NS, _doc(n), 100 + n, 0), 1.0 / (n + 1), n + 1, None, False, 0)


def test_the_walk_keeps_the_fused_order_and_says_when_a_refill_is_due() -> None:
    fused = [_fused(n) for n in range(10)]
    keys = [f.key for f in fused]
    walk = domain.walk(fused, [keys[0], keys[3], keys[4]], checked=5, size=3)
    assert [f.key for f in walk.page] == [keys[0], keys[3], keys[4]] and not walk.short
    walk = domain.walk(fused, [keys[1]], checked=5, size=3)
    assert walk.short and walk.checked == 5
    assert not domain.walk(fused, [keys[1]], checked=10, size=3).short


async def test_the_margin_replaces_refused_candidates_and_refills_run_only_past_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "content_page_margin", 2)
    monkeypatch.setattr(settings, "content_refill_heads", 3)
    monkeypatch.setattr(settings, "content_refill_rounds", 2)
    fused = [_fused(n) for n in range(20)]
    rounds: list[tuple[list[int], int]] = []
    refused = {0, 1, 4, 5, 6, 7, 8, 9, 10, 11}

    async def check(org_id: int, batch: Sequence[Fused], wanted: int, *a: Any) -> dict[Any, Any]:
        rounds.append(([int.from_bytes(f.key[1], "big") for f in batch], wanted))
        segs = ["s"]
        return {
            f.key: app._Checked(1, {}, segs if i < wanted else [])
            for i, f in enumerate(batch)
            if int.from_bytes(f.key[1], "big") not in refused
        }

    read: list[list[int]] = []

    async def read_segments(org_id: int, page: Sequence[Fused], checked: Any, *a: Any) -> None:
        read.append([int.from_bytes(f.key[1], "big") for f in page if not checked[f.key].segments])

    monkeypatch.setattr(app, "_check", check)
    monkeypatch.setattr(app, "_read_segments", read_segments)
    far = asyncio.get_running_loop().time() + 60

    async def page(size: int, at: float = far) -> tuple[Any, Any]:
        rounds.clear()
        read.clear()
        by_ns = {NS: _entry("docs", NS, 1)}
        lost = app._Lost()
        found = await app._page(
            ORG, fused, size, _scope(ANA), HeadCheck(), frozenset(), by_ns, {}, lost, at
        )
        return found, lost

    found, lost = await page(2)
    # 0 and 1 refused: the margin's 2 and 3 replace them, and no refill runs.
    assert [int.from_bytes(f.key[1], "big") for f in found.page] == [2, 3]
    assert rounds == [([0, 1, 2, 3], 2)] and read == [[2, 3]] and not found.short
    found, lost = await page(3)
    # 4 refused too: one refill round of 3 heads (5 to 7, refused), then one more.
    assert [r[0] for r in rounds] == [[0, 1, 2, 3, 4], [5, 6, 7], [8, 9, 10]]
    assert found.short and not lost.cut
    assert [int.from_bytes(f.key[1], "big") for f in found.page] == [2, 3]
    # The deadline stops the refills, and says so.
    found, lost = await page(3, at=0.0)
    assert lost.cut and len(rounds) == 1


# -- hedging --------------------------------------------------------------------------------


class _Client:
    def __init__(self, name: str) -> None:
        self.name = name
        self.disconnected = False

    async def disconnect(self) -> None:
        self.disconnected = True


@pytest.fixture
def hedging(monkeypatch: pytest.MonkeyPatch) -> Iterator[dict[str, Any]]:
    app.reset()
    monkeypatch.setattr(settings, "content_hedge_min_samples", 3)
    state: dict[str, Any] = {"killed": [], "fresh": []}

    async def search_client(shard: int) -> Any:
        return _Client(f"pooled-{shard}")

    async def fresh_client(shard: int) -> Any:
        client = _Client(f"fresh-{shard}")
        state["fresh"].append(client)
        return client

    async def cancel(client: Any, query_id: str) -> None:
        state["killed"].append((client.name, query_id))

    monkeypatch.setattr(content_directory, "search_client", search_client)
    monkeypatch.setattr(app, "_fresh_client", fresh_client)
    monkeypatch.setattr(store, "cancel", cancel)
    yield state
    app.reset()


async def _drain() -> None:
    for task in list(app._cancels):
        with contextlib.suppress(BaseException):
            await task


def _timed(shard: int, kind: str, *seconds: float) -> None:
    for t in seconds:
        app.answer_times(shard, kind).add(t, settings.content_hedge_window)


def _p(shard: int, kind: str, q: float = domain.HEDGE_AT, least: int = 1) -> float | None:
    window = settings.content_hedge_window
    return app.answer_times(shard, kind).percentile(q, window=window, least=least)


def _staged(shape: str, stage: app.Stage, *seconds: float) -> None:
    for t in seconds:
        app.stage_times(shape, stage).add(t, settings.content_hedge_window)


def _stage_p(shape: str, stage: app.Stage) -> float | None:
    window = settings.content_hedge_window
    return app.stage_times(shape, stage).percentile(1.0, window=window, least=1)


async def test_a_process_with_too_few_answers_of_a_shard_does_not_hedge_there(
    hedging: dict[str, Any],
) -> None:
    sent: list[str] = []

    async def run(client: Any, query_id: str) -> str:
        sent.append(client.name)
        await asyncio.sleep(0.02)
        return str(client.name)

    for _ in range(3):
        assert await app.hedged(1, app.CANDIDATES, run, [9]) == "pooled-1"
    assert sent == ["pooled-1"] * 3 and not hedging["fresh"]
    # Another kind, and another shard, keep their own times.
    assert _p(1, app.PAGE) is None and _p(2, app.CANDIDATES) is None
    assert _p(1, app.CANDIDATES, least=3) is not None


async def test_a_statement_past_the_shards_p95_is_sent_again_and_the_loser_is_killed(
    hedging: dict[str, Any],
) -> None:
    _timed(1, app.CANDIDATES, 0.01, 0.01, 0.01)
    ids: dict[str, str] = {}

    async def run(client: Any, query_id: str) -> str:
        ids[client.name] = query_id
        await asyncio.sleep(5 if client.name.startswith("pooled") else 0.01)
        return str(client.name)

    assert await app.hedged(1, app.CANDIDATES, run, [9]) == "fresh-1"
    await _drain()
    assert hedging["killed"] == [("pooled-1", ids["pooled-1"])]
    assert hedging["fresh"][0].disconnected
    # The first answer wins when the hedge is slower; the hedge is killed.
    hedging["killed"].clear()
    ids.clear()

    async def slow_hedge(client: Any, query_id: str) -> str:
        ids[client.name] = query_id
        await asyncio.sleep(0.05 if client.name.startswith("pooled") else 5)
        return str(client.name)

    assert await app.hedged(1, app.CANDIDATES, slow_hedge, [9]) == "pooled-1"
    await _drain()
    assert hedging["killed"] == [("fresh-1", ids["fresh-1"])]


async def test_a_statement_and_its_hedge_name_the_namespaces_they_read(
    hedging: dict[str, Any],
) -> None:
    """The metering worker splits a statement's CPU over the namespaces its `log_comment`
    names (docs/architecture/content-shards.md#metering): the first statement and its hedge
    both send them after the request's tag."""
    _timed(1, app.CANDIDATES, 0.01, 0.01, 0.01)
    comments: dict[str, str] = {}

    async def run(client: Any, query_id: str) -> str:
        comments[client.name] = ch.query_settings()["log_comment"]
        await asyncio.sleep(5 if client.name.startswith("pooled") else 0.01)
        return str(client.name)

    with ch.query_tag("knowledge.search req_1"):
        assert await app.hedged(1, app.CANDIDATES, run, [9, 4, 9]) == "fresh-1"
    await _drain()
    tag = "knowledge.search req_1 ns=4,9"
    assert comments == {"pooled-1": tag, "fresh-1": tag}


async def test_a_failed_statement_waits_for_its_hedge(hedging: dict[str, Any]) -> None:
    _timed(1, app.PAGE, 0.01, 0.01, 0.01)

    async def run(client: Any, query_id: str) -> str:
        if client.name.startswith("pooled"):
            await asyncio.sleep(0.05)
            raise BackendUnavailableError("a replica went away")
        await asyncio.sleep(0.1)
        return str(client.name)

    assert await app.hedged(1, app.PAGE, run, [9]) == "fresh-1"
    await _drain()


async def test_a_hedges_statements_take_the_requests_query_ids(
    hedging: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    _timed(1, app.RESCORE, 0.01, 0.01, 0.01)
    made = iter(["req-1:1:a", "req-1:2:b"])
    monkeypatch.setattr(ch_request_cost, "request_query_id", lambda tag: next(made))
    ids: list[str] = []

    async def run(client: Any, query_id: str) -> str:
        ids.append(query_id)
        await asyncio.sleep(5 if client.name.startswith("pooled") else 0.01)
        return str(client.name)

    assert await app.hedged(1, app.RESCORE, run, [9]) == "fresh-1"
    await _drain()
    assert ids == ["req-1:1:a", "req-1:2:b"]
    assert hedging["killed"] == [("pooled-1", "req-1:1:a")]
    # Outside a request a statement takes an id of its own.
    monkeypatch.setattr(ch_request_cost, "request_query_id", lambda tag: None)
    ids.clear()

    async def quick(client: Any, query_id: str) -> str:
        ids.append(query_id)
        return query_id

    assert len(await app.hedged(2, app.RESCORE, quick, [9])) == 32


async def test_the_segments_statement_is_timed_as_its_own_kind(
    hedging: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    f = _fused(1)
    row = {"ns_id": NS, "doc_key_hex": _doc(1).hex(), "content_version": 101, "chunk": 0}

    async def page(client: Any, sql: str, params: Any, query_id: str = "") -> list[Any]:
        assert sql.startswith(store.SEGMENTS)
        return [{**row, "segments": [["s"]]}]

    monkeypatch.setattr(store, "page", page)
    checked = {f.key: app._Checked(1, {}, [])}
    far = asyncio.get_running_loop().time() + 60
    await app._read_segments(ORG, [f], checked, app._Lost(), far)
    assert checked[f.key].segments == [["s"]]
    assert _p(1, app.SEGMENTS) is not None and _p(1, app.PAGE) is None


def test_the_answer_times_window_is_read_at_each_call() -> None:
    times = domain.AnswerTimes()
    for t in (5.0, 1.0, 2.0, 3.0):
        times.add(t, 10)
    assert times.percentile(1.0, window=10, least=1) == 5.0
    # A narrower window takes effect at once, on the newest times.
    assert times.percentile(1.0, window=3, least=1) == 3.0
    assert times.percentile(1.0, window=3, least=4) is None
    times.add(1.5, 2)
    assert times.percentile(1.0, window=10, least=1) == 3.0
    assert times.percentile(0.5, window=10, least=1) == 1.5


async def test_a_losing_statement_is_killed_across_the_service_or_on_one_server() -> None:
    class Kill:
        def __init__(self, error: Exception | None, local: Exception | None = None) -> None:
            self.error = error
            self.local = local
            self.sent: list[str] = []

        async def execute(self, sql: str, params: Any = None) -> int:
            self.sent.append(sql)
            raised = self.error if "ON CLUSTER" in sql else self.local
            if raised is not None:
                raise raised
            return 0

    client: Any = Kill(None)
    await store.cancel(client, "q")
    assert client.sent == ["KILL QUERY ON CLUSTER 'default' WHERE query_id = {qid:String} ASYNC"]
    # The cluster is the one `ch_cluster` names; '' kills on the server alone.
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(settings, "ch_cluster", "warehouse")
        client = Kill(None)
        await store.cancel(client, "q")
        assert client.sent == [
            "KILL QUERY ON CLUSTER 'warehouse' WHERE query_id = {qid:String} ASYNC"
        ]
        mp.setattr(settings, "ch_cluster", "")
        client = Kill(None)
        await store.cancel(client, "q")
        assert client.sent == ["KILL QUERY WHERE query_id = {qid:String} ASYNC"]
    # A server with no `default` cluster, or with no Keeper, is one server: it kills it.
    for code in (701, 139):
        client = Kill(RuntimeError(f"Code: {code}. DB::Exception: no cluster"))
        await store.cancel(client, "q")
        assert client.sent[-1] == "KILL QUERY WHERE query_id = {qid:String} ASYNC"
    # Any other failure is not taken for one server.
    client = Kill(RuntimeError("Code: 241. DB::Exception: memory limit"))
    with pytest.raises(RuntimeError):
        await store.cancel(client, "q")
    assert len(client.sent) == 1
    # On one server, a kill that finds the statement already ended is done.
    ended = RuntimeError("Code: 785. DB::Exception: no query to kill")
    client = Kill(RuntimeError("Code: 701. DB::Exception: no cluster"), local=ended)
    await store.cancel(client, "q")
    assert client.sent[-1] == "KILL QUERY WHERE query_id = {qid:String} ASYNC"
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(settings, "ch_cluster", "")
        await store.cancel(Kill(None, local=ended), "q")
        # Any other failure of the kill there raises.
        client = Kill(None, local=RuntimeError("Code: 241. DB::Exception: memory limit"))
        with pytest.raises(RuntimeError):
            await store.cancel(client, "q")


# -- each stage's cut-off -------------------------------------------------------------------


def test_a_stages_cut_off_sets_aside_the_later_stages_but_keeps_its_floor() -> None:
    # 10 s left: the later stages' 3 s set aside.
    assert domain.cut_off(100.0, 110.0, [1.0, 2.0], floor=0.5) == 107.0
    # Later stages slower than the time left: the stage keeps half of it.
    assert domain.cut_off(100.0, 110.0, [20.0], floor=0.5) == 105.0
    # Past the deadline it ends at once.
    assert domain.cut_off(120.0, 110.0, [1.0], floor=0.5) == 120.0
    # A later stage not timed yet may need any of the time left: the stage keeps its floor.
    assert domain.cut_off(100.0, 110.0, [1.0, None], floor=0.5) == 105.0
    assert domain.cut_off(100.0, 110.0, [None], floor=0.2) == 102.0


def test_a_stages_cut_off_sets_aside_each_later_stages_p99_over_its_class(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app.reset()
    monkeypatch.setattr(settings, "content_hedge_min_samples", 2)
    monkeypatch.setattr(settings, "content_stage_floor_share", 0.1)
    _staged(app.SOME, app.Stage.RESCORING, 1.0, 2.0)
    _staged(app.SOME, app.Stage.PAGE, 3.0, 1.0)
    # Another class's times do not count.
    _staged(app.ORG, app.Stage.PAGE, 50.0, 50.0)
    deadline = time.monotonic() + 100.0
    later = (app.Stage.RESCORING, app.Stage.PAGE)
    assert app._cut_off(app.SOME, deadline, later) == pytest.approx(deadline - 5.0)
    # A later stage timed too few times may need any of the time left: the floor alone.
    _staged(app.SOME, app.Stage.CANDIDATES, 5.0)
    every = (app.Stage.CANDIDATES, *later)
    assert app._cut_off(app.SOME, deadline, every) == pytest.approx(deadline - 90.0, abs=0.1)
    _staged(app.SOME, app.Stage.CANDIDATES, 5.0)
    assert app._cut_off(app.SOME, deadline, every) == pytest.approx(deadline - 10.0)
    # So does a class with no times.
    assert app._cut_off(app.ONE, deadline, later) == pytest.approx(deadline - 90.0, abs=0.1)
    # With no later stage, the deadline.
    assert app._cut_off(app.ONE, deadline, ()) == deadline
    app.reset()


async def test_a_search_times_each_stage_whole_under_its_class(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Two rescoring rounds in turn are one rescoring stage, and the page's check and its
    refill round one page stage: a stage's time is its statements' together."""
    fakes = _Search(monkeypatch, [_entry("docs", NS, 1), _entry("more", NS + 1, 1)])
    monkeypatch.setattr(settings, "content_rescore_round", 1)
    monkeypatch.setattr(settings, "content_page_margin", 0)
    monkeypatch.setattr(settings, "content_refill_heads", 1)
    fakes.delays.update(rescore=0.05, page=0.05)
    await app.search(
        "acme", ["docs", "more"], "alpha beta", frozenset({ANA}), limit=1, lexical_weight=LEXICAL
    )
    assert fakes.done.count(("rescore", 1)) == 2 and fakes.done.count(("page", 1)) == 2
    assert (_stage_p(app.SOME, app.Stage.RESCORING) or 0) >= 0.1
    assert (_stage_p(app.SOME, app.Stage.PAGE) or 0) >= 0.1
    assert _stage_p(app.SOME, app.Stage.CANDIDATES) is not None
    assert _stage_p(app.ONE, app.Stage.PAGE) is None


async def test_rescoring_ends_by_the_cut_off_that_leaves_the_page_stage_its_p99(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The page stage took 0.6 s at its p99: rescoring stops 0.6 s before the deadline
    however fast one page statement is, and the page's check is sent then."""
    fakes = _Search(monkeypatch, [_entry("docs", NS, 1), _entry("more", NS + 1, 1)])
    monkeypatch.setitem(OP_SHAPE_BUDGETS_P99_MS[app.OP], app.SOME, 1500)
    monkeypatch.setattr(settings, "content_hedge_min_samples", 3)
    monkeypatch.setattr(settings, "content_stage_floor_share", 0.01)
    monkeypatch.setattr(settings, "content_rescore_round", 1)
    monkeypatch.setattr(app, "_fresh_client", _no_hedge)
    _staged(app.SOME, app.Stage.CANDIDATES, 0.01, 0.01, 0.01)
    _staged(app.SOME, app.Stage.RESCORING, 0.01, 0.01, 0.01)
    _staged(app.SOME, app.Stage.PAGE, 0.6, 0.6, 0.6)
    _timed(1, app.PAGE, 0.01, 0.01, 0.01)
    rounds: list[float] = []
    checked_at: list[float] = []

    async def rescore(client: Any, org_id: int, part: Any, q: Any, **kw: Any) -> list[Rescored]:
        # The first round answers, the second runs past every cut-off.
        rounds.append(time.monotonic())
        if len(rounds) > 1:
            await asyncio.sleep(5)
        return [Rescored(c, 0.5, False, 0) for c in part]

    async def page(client: Any, sql: str, params: Any, query_id: str = "") -> list[Any]:
        checked_at.append(time.monotonic())
        return []

    monkeypatch.setattr(vector_codes, "rescore", rescore)
    monkeypatch.setattr(store, "page", page)
    started = time.monotonic()
    answer = await fakes.search()
    assert len(rounds) == 2 and _reasons(answer) == [("deadline", "partial")]
    assert checked_at and checked_at[0] - started < 1.2


# -- the search on fakes --------------------------------------------------------------------


def _entry(name: str, ns_id: int, shard: int, *, generation: int = 1) -> Entry:
    return Entry(
        "acme", name, ORG, ns_id, (ShardRange(0, 0, shard),), "active", generation, 1, (), ("m",)
    )


def _placed(e: Entry, *, generation: int | None = None, state: str = "active") -> Placed:
    return Placed(ORG, e.ns_id, generation or e.generation, state, 0, "acme", e.namespace)


def _terms(terms: Sequence[int], lists: Mapping[int, int]) -> ScopeStats:
    """A scope's statistics: each term in a tenth of each namespace's 1,000 chunks, at
    `lists[ns]` postings in namespace `ns`."""
    held = {t: {ns: TermStats(100, ((0, 0, n),)) for ns, n in lists.items()} for t in terms}
    slices = {(ns, 1): 1000 for ns in sorted(lists)}
    return ScopeStats(1000 * len(lists), 10_000 * len(lists), held, tuple(sorted(lists)), slices)


def _shard_of(client: Any) -> int:
    return int(client.name.split("-")[1])


def _cut_reads(params: Mapping[str, Any]) -> list[tuple[int, int, int, int]]:
    """The reads cut at a level a candidate statement binds: (namespace, term, level, key)."""
    runs = zip(
        params["x_run_term"],
        params["x_run_ns"],
        params["x_run_level"],
        params["x_run_key"],
        strict=True,
    )
    return [
        (ns, term, level, key)
        for term, nss, levels, keys in runs
        for ns, level, key in zip(nss, levels, keys, strict=True)
    ]


class _Search:
    """A search's stores as fakes: the directory, the access scope, the embedder, the
    scope's term statistics and the shards' statements, each shard's candidate statement
    answering after `delays[shard]` seconds and each other kind (`plan`, `embed`, `stats`,
    ...) after `delays[(kind, shard)]` or `delays[kind]`, each kind or (kind, shard) of
    `held` only once `release` is set, and each of `fail` failing; recording each candidate
    statement's shard and parameters, each other statement as (kind, shard) when sent
    (`asked`) and when answered (`done`), each recall sample offered, and each read of the
    term statistics. A candidate statement returns the bitmaps' counts `counted` holds for
    its namespaces, and a follow-up answers with `follow_placed` for the `placement` rows it
    names. Each term's list in a namespace holds `lists[ns]` postings, 10,000 when not set,
    within the default budget; each slice has `trained` lists; the caller reads every
    namespace but `unreadable`."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, entries: Sequence[Entry]) -> None:
        self.entries = list(entries)
        self.delays: dict[int | str | tuple[str, int], float] = {}
        self.fail: set[str | tuple[str, int]] = set()
        self.held: set[str | tuple[str, int]] = set()
        self.release = asyncio.Event()
        self.placed: dict[int, Placed] = {}
        self.follow_placed: dict[int, Placed] = {}
        self.counted: dict[int, tuple[int, int]] = {}
        self.sent: list[tuple[int, dict[str, Any]]] = []
        self.asked: list[tuple[str, int]] = []
        self.done: list[tuple[str, int]] = []
        self.offered = 0
        self.offered_shards: list[list[int]] = []
        self.shares: dict[int, float] = {}
        self.lists: dict[int, int] = {}
        self.trained = 0
        self.unreadable: set[int] = set()
        self.stats_reads = 0
        self.unembedded: dict[int, int] = {}
        self.lexical = False
        self.resolved = 0
        app.reset()

        async def resolve(org: str, namespaces: Sequence[str]) -> Resolution:
            self.resolved += 1
            return Resolution({e.namespace: e for e in self.entries if e.namespace in namespaces})

        async def shard_scope(org: str, asked: Any, principals: Any, **kw: Any) -> AccessScope:
            read = {ns for ns in asked.values() if ns not in self.unreadable}
            return AccessScope(principals, {ns: HeadTerms() for ns in read}, frozenset(read))

        async def act(kind: str, shard: int = 0) -> None:
            self.asked.append((kind, shard))
            if kind in self.held or (kind, shard) in self.held:
                await self.release.wait()
            await asyncio.sleep(self.delays.get((kind, shard), self.delays.get(kind, 0.0)))
            if kind in self.fail or (kind, shard) in self.fail:
                raise BackendUnavailableError(f"the {kind} statement failed")
            self.done.append((kind, shard))

        async def documents_vector(text: str, model: str, *, reads: Any) -> list[float]:
            await act("embed")
            return [1.0] * DIM

        async def search_client(shard: int) -> Any:
            return _Client(f"pooled-{shard}")

        async def slice_stats(client: Any, org_id: int, models: Any, scope: Any, **kw: Any) -> Any:
            await act("plan", _shard_of(client))
            return {
                ns: SliceStats(
                    ns,
                    m,
                    self.trained,
                    1000,
                    int(1000 * self.shares.get(ns, 1.0)),
                    unembedded=self.unembedded.get(ns, 0),
                )
                for ns, m in models.items()
            }

        async def scope_stats(
            org_id: int, scope: Any, terms: Sequence[int], **kw: Any
        ) -> ScopeStats:
            self.stats_reads += 1
            await act("stats")
            return _terms(terms, {ns: self.lists.get(ns, 10_000) for ns, _ in scope})

        async def candidates(
            client: Any, shard: int, org_id: int, sql: str, params: Any, s: Any
        ) -> ShardAnswer:
            self.sent.append((shard, dict(params)))
            if "a_score" in params:
                await act("follow_up", shard)
                return ShardAnswer(shard, [], [], self._placement(self.follow_placed), {})
            await asyncio.sleep(self.delays.get(shard, 0.0))
            on = [e for e in self.entries if e.shard_ids() == (shard,)]
            vector = [Candidate(shard, e.ns_id, "m", _doc(shard), 1, 0, 5) for e in on]
            lexical = [Hit(e.ns_id, shard, 1, 0, 1, 0, 0, 2.0) for e in on if self.lexical]
            counted = {e.ns_id: self.counted[e.ns_id] for e in on if e.ns_id in self.counted}
            answer = ShardAnswer(shard, vector, lexical, self._placement(), counted)
            if "xk_versions" in params:
                # A filter's exact documents: their chunks come back scored.
                answer.vector = []
                answer.scored = [Rescored(c, 0.9, False, 0) for c in vector]
            return answer

        async def rescore(client: Any, org_id: int, part: Any, q: Any, **kw: Any) -> list[Rescored]:
            await act("rescore", _shard_of(client))
            return [Rescored(c, 0.5, False, 0) for c in part]

        async def completion(client: Any, org_id: int, hits: Any, query_id: str) -> list[Any]:
            await act("completion", _shard_of(client))
            return []

        async def page(client: Any, sql: str, params: Any, query_id: str = "") -> list[Any]:
            await act("segments" if sql.startswith(store.SEGMENTS) else "page", _shard_of(client))
            return []

        def offer(*args: Any, **kw: Any) -> int:
            self.offered += 1
            self.offered_shards.append(sorted(args[2]))
            return 0

        from server.embedding import content as content_embedding

        monkeypatch.setattr(content_directory, "resolve", resolve)
        monkeypatch.setattr(content_directory, "forget", lambda org: None)
        monkeypatch.setattr(access_scope, "shard_scope", shard_scope)
        monkeypatch.setattr(content_embedding, "documents_vector", documents_vector)
        monkeypatch.setattr(content_directory, "search_client", search_client)
        monkeypatch.setattr(vector_codes, "slice_stats", slice_stats)
        monkeypatch.setattr(content_bm25, "scope_stats", scope_stats)
        monkeypatch.setattr(store, "candidates", candidates)
        monkeypatch.setattr(vector_codes, "rescore", rescore)
        monkeypatch.setattr(store, "completion", completion)
        monkeypatch.setattr(store, "page", page)
        monkeypatch.setattr(recall_check, "offer", offer)

    def _placement(self, changed: dict[int, Placed] | None = None) -> dict[int, Placed]:
        rows = {e.ns_id: self.placed.get(e.ns_id, _placed(e)) for e in self.entries}
        return rows | (changed or {})

    async def search(
        self, names: Sequence[str] | None = None, *, limit: int = 20, **kw: Any
    ) -> app.ContentAnswer:
        names = names if names is not None else [e.namespace for e in self.entries]
        return await app.search(
            "acme", names, "alpha beta", frozenset({ANA}), limit=limit, lexical_weight=LEXICAL, **kw
        )


def _reasons(answer: app.ContentAnswer) -> list[tuple[str | None, str]]:
    return [(c.reason, c.state) for c in answer.coverage]


async def test_a_search_whose_plan_drops_words_notes_them_on_its_ledger_row_alone(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # A query of 40 words over 240 namespaces, each word's list there past any target, the
    # later words the commoner: each word cut in every namespace takes about 5 KB of the cut
    # reads' array, so the search drops the commonest. What the search reads is what this
    # test checks, so the deadline leaves a run under coverage all the time it takes; the
    # statements the fit builds, its cost, are counted by
    # `test_words_of_mixed_reads_keep_what_a_build_a_word_keeps_in_two_builds`.
    monkeypatch.setattr(app, "budget_s", lambda shape: 60.0)
    fakes = _Search(monkeypatch, [_entry(f"docs{i}", NS + i, 1) for i in range(WIDEST)])
    query = " ".join(f"word{i}" for i in range(40))
    rank = {t: i for i, t in enumerate(content_bm25.query_terms(query))}

    async def scope_stats(org_id: int, scope: Any, terms: Sequence[int], **kw: Any) -> ScopeStats:
        held = {
            t: {ns: TermStats(1 + rank[t], ((0, 0, 1 << 40),)) for ns, _ in scope} for t in terms
        }
        slices = {s: 1000 for s in scope}
        return ScopeStats(
            1000 * len(slices), 10**7, held, tuple(sorted(ns for ns, _ in scope)), slices
        )

    monkeypatch.setattr(content_bm25, "scope_stats", scope_stats)

    async def search() -> tuple[app.ContentAnswer, dict[str, str]]:
        bag = request_work.begin()
        answer = await app.search(
            "acme", [e.namespace for e in fakes.entries], query, frozenset({ANA}), limit=10,
            lexical_weight=LEXICAL,
        )  # fmt: skip
        return answer, request_work_columns(bag)

    answer, columns = await search()
    dropped = int(columns["out_lexical_words_dropped"])
    assert 0 < dropped < 40 and columns["out_lexical_words_limit"] == "value"
    _, statement = fakes.sent[-1]
    kept = {t for t, i in rank.items() if i < 40 - dropped}
    assert set(statement["x_run_term"]) == kept and statement["x_pair_terms"]
    # The same search with the dropped words past the document-frequency cap: the same
    # statement, its pair reads at the shares the words it reads leave, the same reply and
    # coverage, and no note.
    share = (40 - dropped + 0.5) / 1000
    monkeypatch.setattr(settings, "knowledge_content_lexical_df_share_cap", share)
    capped, plain = await search()
    assert fakes.sent[-1][1] == statement
    assert (capped.hits, capped.coverage) == (answer.hits, answer.coverage)
    assert not any(k.startswith("out_lexical_words") for k in plain)


async def test_a_shard_whose_statement_passes_a_limit_with_no_word_is_sent_none(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Shard 1 holds 40 namespaces and shard 2 one: with the fields' limit lowered under
    shard 1's statement with no word read, it is sent none and its part is named lost as at
    the cut-off, and shard 2 answers."""
    entries = [_entry(f"docs{i}", NS + i, 1) for i in range(40)]
    fakes = _Search(monkeypatch, [*entries, _entry("more", NS + 40, 2)])
    monkeypatch.setattr(store, "_FIELDS", 60)
    answer = await fakes.search()
    assert [s for s, _ in fakes.sent] == [2] and (answer.shards, answer.answered) == (2, 1)
    assert _reasons(answer) == [("deadline", "partial")]


def test_a_search_takes_its_lexical_weight_from_its_caller() -> None:
    """No default of its own: a caller that leaves the weight out is refused, so no caller
    fuses the lexical leg at another weight than the one it means."""
    with pytest.raises(TypeError, match="lexical_weight"):
        app.search("acme", ["docs"], "alpha beta", frozenset({ANA}), limit=20)


async def test_a_lexical_only_search_embeds_nothing_and_sends_the_lexical_leg_alone(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fakes = _Search(monkeypatch, [_entry("docs", NS, 1)])
    fakes.lexical = True
    answer = await fakes.search(lexical_only=True)
    [(_, params)] = fakes.sent
    assert "x_terms" in params and "slices" not in params
    assert "embed" not in {kind for kind, _ in fakes.asked}
    # No namespace is named as waiting on its vectors, and the recall check has no sample.
    assert (answer.coverage, fakes.offered) == ([], 0)
    with pytest.raises(ValueError, match="one leg"):
        await fakes.search(lexical_only=True, vector_only=True)


async def test_a_filtered_search_narrows_each_shard_first_and_checks_the_filters_at_the_page(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Each shard reads the documents that pass first: a shard with few scores theirs
    exactly, its vector rows already rescored; one with many widens each leg by the share
    that passes and names its namespaces in coverage; one whose read failed is sent no
    statement. The page checks the filters again, and a filter with no term is none."""
    fakes = _Search(monkeypatch, [_entry("docs", NS, 1), _entry("notes", NS + 1, 2)])
    checks: list[HeadCheck] = []
    page_sql = store.page_sql

    def recorded(org_id: int, keys: Any, scope: Any, check: HeadCheck, **kw: Any) -> Any:
        checks.append(check)
        return page_sql(org_id, keys, scope, check, **kw)

    async def narrowed(
        client: Any, org_id: int, ns_ids: Any, scope: Any, check: Any, **kw: Any
    ) -> store.Narrowed:
        fakes.asked.append(("narrow", _shard_of(client)))
        if ns_ids == [NS]:
            return store.Narrowed(check.filters, exact=((NS, _doc(1), 7),))
        return store.Narrowed(check.filters, shares={NS + 1: 0.25}, unscanned=unscanned)

    unscanned = False
    fused: list[Ranked] = []
    fuse = domain.fuse

    def recorded_fuse(vector: Any, lexical: Any, **kw: Any) -> Any:
        fused.extend(vector)
        return fuse(vector, lexical, **kw)

    monkeypatch.setattr(store, "page_sql", recorded)
    monkeypatch.setattr(store, "narrowed", narrowed)
    monkeypatch.setattr(domain, "fuse", recorded_fuse)
    f = store.SearchFilter(formats=("md",), sessions=("s1",))
    answer = await fakes.search(filters=f)
    sent = dict(fakes.sent)
    assert (sent[1]["xk_versions"], "slices" in sent[1]) == ([7], False)
    keep = vector_leg.keep(2)
    assert (sent[2]["keep"], sent[2]["x_vkeep"], sent[2]["f_formats"]) == (4 * keep, keep, ["md"])
    # The exact shard's rows join rescoring's before fusion.
    assert {(r.shard, r.score) for r in fused} == {(1, 0.9), (2, 0.5)}
    assert checks and {c.filters for c in checks} == {f}
    [widened] = [c for c in answer.coverage if c.reason == app.FILTER_WIDENED]
    assert (widened.state, widened.namespaces) == ("partial", ["notes"])
    # A filtered leg is no sample of its recall.
    assert fakes.offered == 0
    # A shard whose scan was refused names its namespaces apart.
    unscanned = True
    answer = await fakes.search(filters=f)
    [refused] = [c for c in answer.coverage if c.reason.startswith("filter_")]
    assert (refused.reason, refused.namespaces) == (app.FILTER_UNSCANNED, ["notes"])
    unscanned = False

    async def failing(client: Any, *args: Any, **kw: Any) -> store.Narrowed:
        if _shard_of(client) == 2:
            raise BackendUnavailableError("the narrowing failed")
        return await narrowed(client, *args, **kw)

    monkeypatch.setattr(store, "narrowed", failing)
    fakes.sent.clear()
    answer = await fakes.search(filters=f)
    assert [shard for shard, _ in fakes.sent] == [1]
    assert ("input_unavailable", "partial") in _reasons(answer)
    fakes.sent.clear()
    fakes.asked.clear()
    await fakes.search(filters=store.SearchFilter(prefixes=("",)))
    assert "narrow" not in {kind for kind, _ in fakes.asked}
    assert all("xk_versions" not in p and "x_vkeep" not in p for _, p in fakes.sent)
    assert fakes.offered == 1


async def test_a_filtered_search_widens_each_namespace_of_a_shard_by_its_own_share(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Two namespaces on one shard, a filter passing half of one and a hundredth of the
    other: each slice probes at its own namespace's share and each namespace's lexical read
    widens by its own, while the shard keeps its vector rows by the smaller share. A shard
    that found every passing document keeps their keys in its scans at its own depth and
    names no namespace."""
    fakes = _Search(monkeypatch, [_entry("docs", NS, 1), _entry("notes", NS + 1, 1)])
    fakes.trained = 1023
    fakes.lists = {NS: 100_000, NS + 1: 100_000}
    monkeypatch.setattr(settings, "content_exhaustive_rows", 0)
    shares = {NS: 0.5, NS + 1: 0.01}
    passing: tuple[tuple[int, bytes], ...] | None = None

    async def narrowed(
        client: Any, org_id: int, ns_ids: Any, scope: Any, check: Any, **kw: Any
    ) -> store.Narrowed:
        return store.Narrowed(check.filters, passing=passing, shares=shares)

    monkeypatch.setattr(store, "narrowed", narrowed)
    f = store.SearchFilter(sessions=("s1",))
    table = parse_probe_table(settings.content_probe_table)
    probes = {ns: vl.probes(table, lists=1023, slice_count=2, share=s) for ns, s in shares.items()}
    assert probes[NS] != probes[NS + 1]
    keep = vector_leg.keep(1)

    async def sent() -> tuple[dict[str, Any], list[LegCoverage]]:
        fakes.sent.clear()
        answer = await fakes.search(filters=f)
        [(_, params)] = fakes.sent
        assert dict(zip(params["ivf_ns"], params["ivf_p"], strict=True)) == probes
        # A term of 100,000 postings: docs reads it to its cut, notes widened 8 times reads
        # it whole.
        assert params["x_whole_ns"] == [[NS + 1]]
        assert params["x_run_ns"] and all(run == [NS] for run in params["x_run_ns"])
        return params, answer.coverage

    params, coverage = await sent()
    assert (params["keep"], params["x_vkeep"]) == (8 * keep, keep)
    [widened] = [c for c in coverage if c.reason == app.FILTER_WIDENED]
    assert widened.namespaces == ["docs", "notes"]
    passing = ((NS, _doc(1)), (NS + 1, _doc(2)))
    params, coverage = await sent()
    lexical = app.completion_count(fakes.entries)
    assert (params["keep"], params["x_keep"], "x_vkeep" in params) == (keep, lexical, False)
    assert params["xp"] == sorted(passing)
    assert not [c for c in coverage if (c.reason or "").startswith("filter_")]


async def test_a_refused_scan_and_a_widened_one_are_each_named(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A shard whose filter's scan was refused and another whose scan found too many
    documents are each named under their own reason, beside a lexical read cut short."""
    fakes = _Search(
        monkeypatch, [_entry("docs", NS, 1), _entry("notes", NS + 1, 2), _entry("kb", NS + 2, 3)]
    )
    fakes.lists = {NS: 100_000}

    async def narrowed(
        client: Any, org_id: int, ns_ids: Any, scope: Any, check: Any, **kw: Any
    ) -> store.Narrowed:
        if ns_ids == [NS + 2]:
            return store.Narrowed(check.filters, exact=())
        return store.Narrowed(check.filters, shares={ns_ids[0]: 0.5}, unscanned=ns_ids == [NS])

    monkeypatch.setattr(store, "narrowed", narrowed)
    answer = await fakes.search(filters=store.SearchFilter(sessions=("s1",)))
    assert [(c.reason, c.namespaces) for c in answer.coverage] == [
        (app.FILTER_UNSCANNED, ["docs"]),
        (app.FILTER_WIDENED, ["notes"]),
        ("lexical_capped", ["docs"]),
    ]


async def test_a_search_sends_one_statement_a_shard_and_its_class_of_c(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    one = _Search(monkeypatch, [_entry("docs", NS, 1)])
    answer = await one.search()
    assert (answer.shards, answer.answered, answer.coverage) == (1, 1, [])
    assert [(s, p["x_keep"]) for s, p in one.sent] == [(1, 800)]
    five = _Search(monkeypatch, [_entry(f"docs{i}", NS + i, 1 + i % 3) for i in range(5)])
    answer = await five.search()
    assert sorted(s for s, _ in five.sent) == [1, 2, 3] and answer.answered == 3
    assert {p["x_keep"] for _, p in five.sent} == {1600}


@pytest.mark.parametrize(
    ("setting", "limit", "depth"),
    [(100, 10, 100), (100, 33, 100), (100, 34, 102), (100, 100, 300), (400, 100, 400)],
)
async def test_a_search_rescores_and_fuses_the_settings_depth_or_three_times_a_deeper_page(
    monkeypatch: pytest.MonkeyPatch, setting: int, limit: int, depth: int
) -> None:
    monkeypatch.setattr(settings, "knowledge_content_fusion_depth", setting)
    fakes = _Search(monkeypatch, [_entry("docs", NS, 1)])
    depths: list[int] = []
    least: list[int] = []
    fuse, rescore_rounds = domain.fuse, vector_leg.rescore_rounds

    def fusing(*legs: Any, depth: int, **kw: Any) -> list[Fused]:
        depths.append(depth)
        return fuse(*legs, depth=depth, **kw)

    async def rescoring(*args: Any, **kw: Any) -> vector_leg.Rescoring:
        least.append(kw["least"])
        return await rescore_rounds(*args, **kw)

    monkeypatch.setattr(domain, "fuse", fusing)
    monkeypatch.setattr(vector_leg, "rescore_rounds", rescoring)
    await fakes.search(limit=limit)
    assert depths == least == [depth]


@pytest.mark.parametrize("namespaces", [1, 5, 40])
@pytest.mark.parametrize("shards", [1, 3])
async def test_each_namespaces_reads_ride_its_shards_one_statement_after_one_statistics_read(
    monkeypatch: pytest.MonkeyPatch, namespaces: int, shards: int
) -> None:
    entries = [_entry(f"docs{i}", NS + i, 1 + i % shards) for i in range(namespaces)]
    fakes = _Search(monkeypatch, entries)
    # Half the namespaces hold a list past the target, cut at its boundary.
    for e in entries[::2]:
        fakes.lists[e.ns_id] = 50_000
    await fakes.search()
    held = sorted({e.shard_ids()[0] for e in entries})
    assert sorted(s for s, _ in fakes.sent) == held and fakes.stats_reads == 1
    # Each statement reads both terms in each namespace its shard holds, and no other.
    for shard, params in fakes.sent:
        on = {e.ns_id for e in entries if e.shard_ids() == (shard,)}
        # The words read whole name their namespaces; those cut at a key, theirs.
        groups = zip(params["x_whole_terms"], params["x_whole_ns"], strict=True)
        through = [(ns, t) for terms, nss in groups for t in terms for ns in nss]
        cut = [(ns, t) for ns, t, _, _ in _cut_reads(params)]
        assert sorted(through + cut) == sorted((ns, t) for ns in on for t in (ALPHA, BETA))
        assert {ns for ns, _ in cut} == {e.ns_id for e in entries[::2]} & on


async def test_a_search_names_the_namespaces_whose_read_stopped_at_their_boundary(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    entries = [
        _entry("a", NS, 1),
        _entry("b", NS + 1, 2),
        _entry("c", NS + 2, 1),
        _entry("hidden", NS + 3, 2),
    ]
    fakes = _Search(monkeypatch, entries)
    # Lists past the target in a, b and the namespace the caller cannot read; c's is within.
    for ns in (NS, NS + 1, NS + 3):
        fakes.lists[ns] = 50_000
    fakes.unreadable = {NS + 3}
    answer = await fakes.search()
    [entry] = answer.coverage
    assert (entry.leg, entry.state, entry.reason, entry.lexical, entry.namespaces) == (
        "knowledge",
        "partial",
        "lexical_capped",
        "capped",
        ["a", "b"],
    )
    # Within the target everywhere: nothing cut, the leg searched.
    fakes.lists.clear()
    assert (await fakes.search()).coverage == []
    # A term above the cap draws no read, so no cut.
    fakes.lists[NS] = 50_000
    monkeypatch.setattr(settings, "knowledge_content_lexical_df_share_cap", 0.05)
    assert (await fakes.search()).coverage == []


async def test_a_reason_before_the_cut_keeps_its_entry_and_marks_the_leg_capped(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fakes = _Search(monkeypatch, [_entry("docs", NS, 1), _entry("more", NS + 1, 2)])
    fakes.lists[NS] = 50_000
    monkeypatch.setitem(OP_SHAPE_BUDGETS_P99_MS[app.OP], app.SOME, 200)
    fakes.delays[2] = 5.0
    [entry] = (await fakes.search()).coverage
    assert (entry.reason, entry.lexical, entry.namespaces) == ("deadline", "capped", None)


def test_c_is_read_when_a_search_counts_it(monkeypatch: pytest.MonkeyPatch) -> None:
    one, two = [_entry("docs", NS, 1)], [_entry("docs", NS, 1), _entry("more", NS + 1, 1)]
    assert (app.completion_count(one), app.completion_count(two)) == (800, 1600)
    monkeypatch.setattr(settings, "knowledge_content_lexical_completion_one_namespace", 300)
    monkeypatch.setattr(settings, "knowledge_content_lexical_completion_more_namespaces", 900)
    assert (app.completion_count(one), app.completion_count(two)) == (300, 900)


async def test_the_class_and_c_count_the_namespaces_the_scope_resolved(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Two namespaces asked, one of them not the caller's: the search is of one namespace,
    its budget and its C both."""
    fakes = _Search(monkeypatch, [_entry("docs", NS, 1)])
    budget_shape_var.set("")
    answer = await fakes.search(["docs", "gone"])
    assert answer.answered == 1 and [p["x_keep"] for _, p in fakes.sent] == [800]
    assert budget_shape_var.get() == app.ONE
    assert app.completion_count([_entry("docs", NS, 1)]) == 800


async def test_a_search_answers_at_its_deadline_marked_incomplete_naming_no_shard(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fakes = _Search(monkeypatch, [_entry("docs", NS, 1), _entry("more", NS + 1, 2)])
    monkeypatch.setitem(OP_SHAPE_BUDGETS_P99_MS[app.OP], app.SOME, 200)
    fakes.delays[2] = 5.0
    started = asyncio.get_running_loop().time()
    answer = await fakes.search()
    assert asyncio.get_running_loop().time() - started < 2.0
    assert (answer.shards, answer.answered) == (2, 1)
    [entry] = answer.coverage
    assert (entry.leg, entry.state, entry.reason, entry.namespaces) == (
        "knowledge",
        "partial",
        "deadline",
        None,
    )
    assert "shard" not in entry.model_dump_json()


@pytest.mark.parametrize("kind", ["rescore", "completion", "page"])
async def test_a_later_stage_past_its_cut_off_is_cut_and_the_search_answers_by_its_deadline(
    monkeypatch: pytest.MonkeyPatch, kind: str
) -> None:
    fakes = _Search(monkeypatch, [_entry("docs", NS, 1)])
    fakes.lexical = True
    monkeypatch.setitem(OP_SHAPE_BUDGETS_P99_MS[app.OP], app.ONE, 300)
    fakes.delays[kind] = 5.0
    started = asyncio.get_running_loop().time()
    answer = await fakes.search(["docs"])
    assert asyncio.get_running_loop().time() - started < 2.0
    assert answer.answered == 1 and _reasons(answer) == [("deadline", "partial")]


async def test_the_source_key_read_answers_by_the_deadline(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    @contextlib.asynccontextmanager
    async def connection() -> Any:
        await asyncio.sleep(5)
        yield None

    monkeypatch.setattr(pg, "connection", connection)
    head = {"wrapped_key": "AB", "source_id": "s", "key_no": 1}
    f = _fused(1)
    checked = {f.key: app._Checked(1, head, ["s"])}
    lost = app._Lost()
    by_ns = {NS: _entry("docs", NS, 1)}
    at = asyncio.get_running_loop().time() + 0.05
    assert await app._hits("acme", [f], checked, by_ns, lost, at) == ({}, set())
    assert lost.cut and not lost.failed


class _HeldKeys:
    """The page stage's reads for two candidates whose source keys are gone, one on each of
    shards 1 and 2, which legal holds keep through `held_keys` rows: each shard's read
    waits `delays[shard]` and fails for a shard of `failing`."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.document = DocumentKey(os.urandom(32))
        self.delays: dict[int, float] = {}
        self.failing: set[int] = set()
        self.opened: list[tuple[int, DocumentKey]] = []
        head = {
            "wrapped_key": "AB",
            "source_id": "s",
            "key_no": 1,
            "title": "t",
            "tags": [],
            "source_class": "",
            "revision": 1,
        }
        enc = base64.b64encode(b"sealed").decode()
        rows = [(0, 0, 4, 1, enc, False, "", 0)]
        self.page = [_fused(1), replace(_fused(2), shard=2, key=(NS + 1, _doc(2), 102, 0))]
        self.checked = {
            f.key: app._Checked(f.shard, {**head, "source_uri": f"doc://{f.shard}"}, rows)
            for f in self.page
        }
        self.by_ns = {NS: _entry("docs", NS, 1), NS + 1: _entry("more", NS + 1, 2)}

        @contextlib.asynccontextmanager
        async def connection() -> Any:
            yield None

        async def read_keys(_conn: Any, _org: str, _refs: Any) -> dict[Any, Any]:
            return {}

        async def search_client(shard_id: int) -> int:
            return shard_id

        async def held_document_keys(entry: Entry, shard: int, versions: Any) -> dict[Any, Any]:
            await asyncio.sleep(self.delays.get(shard, 0))
            if shard in self.failing:
                raise ConnectionError("the shard is down")
            return {v: self.document for v in versions}

        def opened(_rows: Any, key: DocumentKey, _org_id: int, ns_id: int, *_a: Any) -> list[Any]:
            self.opened.append((ns_id, key))
            return [app.segments.Segment(0, 1, 0, 4, "kept")]

        monkeypatch.setattr(pg, "connection", connection)
        monkeypatch.setattr(app.source_keys, "read_keys", read_keys)
        monkeypatch.setattr(content_directory, "search_client", search_client)
        monkeypatch.setattr(app.shard_holds, "held_document_keys", held_document_keys)
        monkeypatch.setattr(app.segments, "opened", opened)
        monkeypatch.setattr(app.segments, "window_text", lambda _opened, _i: "kept")

    async def hits(self, lost: app._Lost, wait_s: float = 5.0) -> list[str]:
        at = asyncio.get_running_loop().time() + wait_s
        found, _ = await app._hits("acme", self.page, self.checked, self.by_ns, lost, at)
        return sorted(h.namespace for h in found.values())


async def test_a_version_a_document_hold_keeps_opens_through_its_held_key(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    held = _HeldKeys(monkeypatch)
    lost = app._Lost()
    assert await held.hits(lost) == ["docs", "more"]
    assert sorted(held.opened) == [(NS, held.document), (NS + 1, held.document)]
    assert not lost.cut and not lost.failed


async def test_a_held_key_read_past_the_deadline_loses_its_shards_versions_alone(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    held = _HeldKeys(monkeypatch)
    held.delays[2] = 5.0
    lost = app._Lost()
    started = asyncio.get_running_loop().time()
    assert await held.hits(lost, wait_s=0.2) == ["docs"]
    assert asyncio.get_running_loop().time() - started < 2.0
    assert lost.cut and not lost.failed


async def test_a_held_key_read_that_fails_loses_its_shards_versions_alone(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    held = _HeldKeys(monkeypatch)
    held.failing.add(2)
    lost = app._Lost()
    assert await held.hits(lost) == ["docs"]
    assert lost.failed and not lost.cut


@pytest.mark.parametrize("kind", ["rescore", "completion", "page", "follow_up"])
async def test_a_shard_that_fails_after_its_candidates_loses_its_part_alone(
    monkeypatch: pytest.MonkeyPatch, kind: str
) -> None:
    fakes = _Search(monkeypatch, [_entry("docs", NS, 1), _entry("more", NS + 1, 2)])
    fakes.lexical = True
    # Each shard returns one candidate, so a drained shard is asked below its bound.
    monkeypatch.setattr(vector_leg, "keep", lambda shards: 1)
    fakes.fail.add((kind, 2))
    answer = await fakes.search()
    assert answer.answered == 2 and _reasons(answer) == [("input_unavailable", "partial")]
    assert answer.coverage[0].namespaces is None
    # Shard 1's statement of that stage answered, and its candidate reached the page.
    assert (kind, 1) in fakes.done and ("page", 1) in fakes.done
    # The follow-up is timed under its own kind: two searches time two candidate
    # statements.
    fakes.fail.clear()
    await fakes.search()
    assert _p(1, app.FOLLOW_UP) is not None
    assert _p(1, app.CANDIDATES, least=2) is not None and _p(1, app.CANDIDATES, least=3) is None


@pytest.mark.parametrize("failed", [True, False])
async def test_a_shard_whose_plan_fails_or_is_late_is_sent_no_statement_and_loses_its_part(
    monkeypatch: pytest.MonkeyPatch, failed: bool
) -> None:
    """The later stages each took 0.1 s at their p99: shard 2's plan, failed or still read
    0.7 s in, leaves shard 1's statement sent and answered by the deadline."""
    fakes = _Search(monkeypatch, [_entry("docs", NS, 1), _entry("more", NS + 1, 2)])
    monkeypatch.setitem(OP_SHAPE_BUDGETS_P99_MS[app.OP], app.SOME, 1000)
    monkeypatch.setattr(settings, "content_hedge_min_samples", 3)
    for stage in app.Stage:
        _staged(app.SOME, stage, 0.1, 0.1, 0.1)
    if failed:
        fakes.fail.add(("plan", 2))
    else:
        fakes.delays[("plan", 2)] = 5.0
    started = time.monotonic()
    answer = await fakes.search()
    assert time.monotonic() - started < 2.0
    assert [s for s, _ in fakes.sent] == [1] and (answer.shards, answer.answered) == (2, 1)
    assert _reasons(answer) == [("input_unavailable" if failed else "deadline", "partial")]
    assert fakes.offered == 0


# Shard 2's plan, or its candidate statement, runs past the budget.
@pytest.mark.parametrize("slow", [("plan", 2), 2])
async def test_a_process_with_no_stage_times_answers_from_the_shard_that_answered(
    monkeypatch: pytest.MonkeyPatch, slow: tuple[str, int] | int
) -> None:
    """Each stage keeps its floor alone while a stage after it is timed fewer than
    `content_hedge_min_samples` times: shard 1's statement is sent and answered, and its
    candidates rescored and checked for the page, search after search, each answering by the
    deadline. A plan that answered is read once and kept."""
    fakes = _Search(monkeypatch, [_entry("docs", NS, 1), _entry("more", NS + 1, 2)])
    monkeypatch.setitem(OP_SHAPE_BUDGETS_P99_MS[app.OP], app.SOME, 200)
    monkeypatch.setattr(settings, "content_hedge_min_samples", 10)
    fakes.delays[slow] = 5.0
    for _ in range(6):
        fakes.sent.clear()
        fakes.done.clear()
        started = time.monotonic()
        answer = await fakes.search()
        assert time.monotonic() - started < 0.4
        assert sorted(s for s, _ in fakes.sent) == ([1, 2] if slow == 2 else [1])
        assert (answer.shards, answer.answered) == (2, 1)
        assert ("rescore", 1) in fakes.done and ("page", 1) in fakes.done
        assert _reasons(answer) == [("deadline", "partial")]
    assert fakes.asked.count(("plan", 1)) == 1
    if slow == 2:
        assert fakes.asked.count(("plan", 2)) == 1


async def test_a_stage_that_sent_no_statement_is_not_timed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A stage that ran nothing says nothing of what it takes: kept as a time near 0, it
    would leave the stages before it the whole deadline."""
    fakes = _Search(monkeypatch, [_entry("docs", NS, 1), _entry("more", NS + 1, 2)])
    monkeypatch.setitem(OP_SHAPE_BUDGETS_P99_MS[app.OP], app.SOME, 200)
    # Every plan runs past its cut-off: no stage sends a statement.
    fakes.held.add("plan")
    answer = await fakes.search()
    assert answer.answered == 0 and not fakes.sent
    assert [_stage_p(app.SOME, stage) for stage in app.Stage] == [None, None, None]
    # Every candidate statement runs past its cut-off: no rescoring or page is sent. The
    # plans, released, are kept, and the next search plans from them.
    fakes.release.set()
    fakes.delays[1] = fakes.delays[2] = 5.0
    answer = await fakes.search()
    assert answer.answered == 0 and len(fakes.sent) == 2
    assert _stage_p(app.SOME, app.Stage.CANDIDATES) is not None
    assert _stage_p(app.SOME, app.Stage.RESCORING) is None
    assert _stage_p(app.SOME, app.Stage.PAGE) is None


@pytest.mark.parametrize("failed", [True, False])
async def test_term_statistics_failed_or_late_send_each_shard_its_vector_leg_alone(
    monkeypatch: pytest.MonkeyPatch, failed: bool
) -> None:
    """The scope's term statistics fail, or are still read at their cut-off: each shard is
    sent its vector leg alone, it answers and reaches the page, and the coverage says what
    was lost."""
    fakes = _Search(monkeypatch, [_entry("docs", NS, 1)])
    fakes.lexical = True
    monkeypatch.setitem(OP_SHAPE_BUDGETS_P99_MS[app.OP], app.ONE, 1000)
    if failed:
        fakes.fail.add("stats")
    else:
        fakes.delays["stats"] = 5.0
    started = time.monotonic()
    answer = await fakes.search()
    assert time.monotonic() - started < 2.0
    [(_, params)] = fakes.sent
    assert "x_terms" not in params and "slices" in params
    assert answer.answered == 1 and ("page", 1) in fakes.done
    assert _reasons(answer) == [("input_unavailable" if failed else "deadline", "partial")]
    # The vector leg lost nothing: its rescoring is still a recall sample.
    assert fakes.offered == 1


async def test_a_whole_org_search_offers_the_recall_check_the_shards_its_slices_read_alone(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Shard 1 reads the org's lists, which its slices' recall does not measure: the
    recall check is offered shard 2's slices alone."""
    from server.knowledge.app import org_lists

    fakes = _Search(monkeypatch, [_entry("docs", NS, 1), _entry("ops", NS + 1, 2)])

    async def search_lists(org_id: int, model: str, query: Any, **kw: Any) -> Any:
        return (5,), frozenset({(1, NS)})

    monkeypatch.setattr(org_lists, "search_lists", search_lists)
    await fakes.search(whole_org=True)
    sent = {shard: params for shard, params in fakes.sent}
    assert sent[1]["org_lists"] == [5] and "org_lists" not in sent[2]
    assert fakes.offered_shards == [[2]]


async def test_late_term_statistics_run_on_and_the_next_search_plans_from_them(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The rollup read runs past its cut-off: that search sends the vector leg alone, but
    the read runs on and fills the scope's entry, and the next searches plan their lexical
    leg from it. The rollup is read once."""
    scope_stats = content_bm25.scope_stats
    fakes = _Search(monkeypatch, [_entry("docs", NS, 1)])
    monkeypatch.setattr(content_bm25, "scope_stats", scope_stats)
    monkeypatch.setitem(OP_SHAPE_BUDGETS_P99_MS[app.OP], app.ONE, 300)
    reads: list[Sequence[int]] = []

    async def scope_rows(org_id: int, slices: Any, terms: Sequence[int]) -> list[Any]:
        reads.append(terms)
        await fakes.release.wait()
        corpus = {"refreshed_ms": 1, "chunks": 1000, "postings": 10_000}
        # Each term's list within the target: read whole, so no namespace is cut.
        held = {"chunks": 100, "crossings": [(0, 0, 10_000)]}
        rows = [{"term": t, "ns_id": NS, "shard": 1, **held} for t in terms]
        return [{**rows[0], **corpus}, *rows[1:]]

    monkeypatch.setattr(content_term_stats, "scope_rows", scope_rows)
    answer = await fakes.search()
    [(_, params)] = fakes.sent
    assert "x_terms" not in params and _reasons(answer) == [("deadline", "partial")]
    fakes.release.set()
    for _ in range(2):
        fakes.sent.clear()
        answer = await fakes.search()
        [(_, params)] = fakes.sent
        assert params["x_terms"] == content_bm25.query_terms("alpha beta")
        assert answer.coverage == [] and len(reads) == 1


async def test_a_late_plan_runs_on_and_the_next_search_sends_its_shard_a_statement(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Shard 2's plan runs past its cut-off: that search sends it no statement, but the read
    runs on and keeps the plan, and the next searches plan shard 2 from it and send both
    shards their statements. Each plan is read once."""
    fakes = _Search(monkeypatch, [_entry("docs", NS, 1), _entry("more", NS + 1, 2)])
    monkeypatch.setitem(OP_SHAPE_BUDGETS_P99_MS[app.OP], app.SOME, 300)
    fakes.held.add(("plan", 2))
    answer = await fakes.search()
    assert [s for s, _ in fakes.sent] == [1] and _reasons(answer) == [("deadline", "partial")]
    fakes.release.set()
    for _ in range(2):
        fakes.sent.clear()
        answer = await fakes.search()
        assert sorted(s for s, _ in fakes.sent) == [1, 2] and answer.coverage == []
        assert sorted(k for k in fakes.asked if k[0] == "plan") == [("plan", 1), ("plan", 2)]


async def test_searches_that_miss_the_same_plan_or_term_statistics_share_one_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Searches at once over a cold scope: each shard's plan and the rollup are read once
    for them all, and every search answers in full."""
    scope_stats = content_bm25.scope_stats
    fakes = _Search(monkeypatch, [_entry("docs", NS, 1), _entry("more", NS + 1, 2)])
    monkeypatch.setattr(content_bm25, "scope_stats", scope_stats)
    fakes.delays["plan"] = 0.05
    reads: list[Sequence[int]] = []

    async def scope_rows(org_id: int, slices: Any, terms: Sequence[int]) -> list[Any]:
        reads.append(terms)
        await asyncio.sleep(0.05)
        return []

    monkeypatch.setattr(content_term_stats, "scope_rows", scope_rows)
    answers = await asyncio.gather(*(fakes.search() for _ in range(5)))
    assert [(a.answered, a.coverage) for a in answers] == [(2, [])] * 5
    assert sorted(k for k in fakes.asked if k[0] == "plan") == [("plan", 1), ("plan", 2)]
    assert len(reads) == 1 and len(fakes.sent) == 10


async def test_a_shared_plan_or_term_statistics_read_counts_on_no_search_scan_slots(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Two searches on different scan slot accounts share each plan read and the rollup
    read, which run on no account: one search's refused claim fails no other search."""
    scope_stats = content_bm25.scope_stats
    fakes = _Search(monkeypatch, [_entry("docs", NS, 1), _entry("more", NS + 1, 2)])
    monkeypatch.setattr(content_bm25, "scope_stats", scope_stats)
    fakes.delays["plan"] = 0.05
    slice_stats = vector_codes.slice_stats
    accounts: list[scan_slots.Account | None] = []

    async def plans(*args: Any, **kw: Any) -> Any:
        accounts.append(scan_slots.ACCOUNT.get())
        return await slice_stats(*args, **kw)

    async def scope_rows(org_id: int, slices: Any, terms: Sequence[int]) -> list[Any]:
        accounts.append(scan_slots.ACCOUNT.get())
        await asyncio.sleep(0.05)
        return []

    async def search(org: str) -> app.ContentAnswer:
        scan_slots.ACCOUNT.set(scan_slots.Account(org, admitted=False, permits=1))
        return await fakes.search()

    monkeypatch.setattr(vector_codes, "slice_stats", plans)
    monkeypatch.setattr(content_term_stats, "scope_rows", scope_rows)
    answers = await asyncio.gather(search("acme"), search("globex"))
    assert [(a.answered, a.coverage) for a in answers] == [(2, [])] * 2
    assert sorted(k for k in fakes.asked if k[0] == "plan") == [("plan", 1), ("plan", 2)]
    assert accounts == [None, None, None]


@pytest.mark.parametrize("stuck", ["plan", "stats"])
async def test_a_search_sends_its_own_read_once_the_shared_one_is_older_than_a_few_budgets(
    monkeypatch: pytest.MonkeyPatch, stuck: str
) -> None:
    """Shard 2's plan read, or the rollup read, stalls. A later search joins it while it is
    younger than `content_shared_read_budgets` of the class's budgets and loses that part
    too; once it is that old, a search sends a read of its own, which answers, and the
    search after that reads what it kept."""
    scope_stats = content_bm25.scope_stats
    fakes = _Search(monkeypatch, [_entry("docs", NS, 1), _entry("more", NS + 1, 2)])
    monkeypatch.setattr(content_bm25, "scope_stats", scope_stats)
    monkeypatch.setitem(OP_SHAPE_BUDGETS_P99_MS[app.OP], app.SOME, 300)
    # The shared reads' ages, which the test moves.
    now = [0.0]
    monkeypatch.setattr(app, "_plan_reads", SingleFlight(clock=lambda: now[0]))
    monkeypatch.setattr(content_bm25, "_READS", SingleFlight(clock=lambda: now[0]))
    reads: list[Sequence[int]] = []

    async def scope_rows(org_id: int, slices: Any, terms: Sequence[int]) -> list[Any]:
        reads.append(terms)
        if stuck == "stats" and len(reads) == 1:
            await fakes.release.wait()
        return []

    def sent() -> int:
        return fakes.asked.count(("plan", 2)) if stuck == "plan" else len(reads)

    monkeypatch.setattr(content_term_stats, "scope_rows", scope_rows)
    if stuck == "plan":
        fakes.held.add(("plan", 2))
    # Off its default, so the search must read the setting when it runs.
    monkeypatch.setattr(settings, "content_shared_read_budgets", 2.5)
    shared_age = 0.3 * settings.content_shared_read_budgets
    for age in (0.0, 0.3, shared_age - 0.01):
        now[0] = age
        answer = await fakes.search()
        assert _reasons(answer) == [("deadline", "partial")] and sent() == 1
    now[0] = shared_age
    fakes.held.clear()
    for _ in range(2):
        answer = await fakes.search()
        assert (answer.answered, answer.coverage) == (2, []) and sent() == 2


async def test_the_counts_a_search_keeps_in_a_slices_plan_leave_its_expiry_as_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Each candidate statement's counts refresh the slice's kept plan, but the plan still
    expires a TTL after its read: a caller that searches more often than the TTL reads it
    again then, so a raised probe count or a new generation reaches it."""
    fakes = _Search(monkeypatch, [_entry("docs", NS, 1)])
    clock = ManualClock(t=100.0)
    for module in (app, vector_leg, ttl_cache):
        monkeypatch.setattr(module, "time", clock)
    monkeypatch.setattr(app.settings, "knowledge_bm25_corpus_ttl_s", 60.0)
    fakes.counted[NS] = (400, 1000)

    def readable() -> list[int]:
        keys = app._slice_stats.keys_where(lambda key: True)
        return [kept[1].readable for k in keys if (kept := app._slice_stats.get(k))]

    for at, reads in ((100, 1), (125, 1), (150, 1), (175, 2)):
        clock.t = at
        answer = await fakes.search()
        assert answer.coverage == [] and fakes.asked.count(("plan", 1)) == reads
        assert readable() == [400]


@pytest.mark.parametrize("failed", [True, False])
async def test_a_query_of_no_terms_reads_no_term_statistics(
    monkeypatch: pytest.MonkeyPatch, failed: bool
) -> None:
    """A query with no term long enough to index has no lexical read to plan: its term
    statistics are not read, so a failed or slow read cannot mark the answer partial."""
    fakes = _Search(monkeypatch, [_entry("docs", NS, 1)])
    monkeypatch.setitem(OP_SHAPE_BUDGETS_P99_MS[app.OP], app.ONE, 300)
    if failed:
        fakes.fail.add("stats")
    else:
        fakes.delays["stats"] = 5.0
    assert content_bm25.query_terms("go") == []
    answer = await app.search(
        "acme", ["docs"], "go", frozenset({ANA}), limit=20, lexical_weight=LEXICAL
    )
    [(_, params)] = fakes.sent
    assert "x_terms" not in params
    assert answer.answered == 1 and answer.coverage == []


async def test_an_embed_past_its_cut_off_sends_the_lexical_leg_alone(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fakes = _Search(monkeypatch, [_entry("docs", NS, 1)])
    monkeypatch.setitem(OP_SHAPE_BUDGETS_P99_MS[app.OP], app.ONE, 1000)
    monkeypatch.setattr(settings, "content_hedge_min_samples", 3)
    for stage in app.Stage:
        _staged(app.ONE, stage, 0.1, 0.1, 0.1)
    fakes.delays["embed"] = 5.0
    started = time.monotonic()
    answer = await fakes.search()
    assert time.monotonic() - started < 2.0
    [(shard, params)] = fakes.sent
    assert "x_terms" in params and "slices" not in params
    assert answer.answered == 1 and _reasons(answer) == [("deadline", "partial")]


async def test_a_lost_completion_keeps_the_rescorings_recall_sample(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fakes = _Search(monkeypatch, [_entry("docs", NS, 1)])
    fakes.lexical = True
    fakes.fail.add("completion")
    answer = await fakes.search()
    assert _reasons(answer) == [("input_unavailable", "partial")] and fakes.offered == 1
    # A lost rescoring statement is no sample.
    fakes.fail = {"rescore"}
    await fakes.search()
    assert fakes.offered == 1


async def test_a_search_names_the_namespaces_whose_chunks_wait_for_a_vector(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The count rides the slice's plan read, kept with it: the search reads no queue row
    and adds nothing to its candidate statement."""
    entries = [_entry("docs", NS, 1), _entry("wiki", NS + 1, 2), _entry("notes", NS + 2, 1)]
    fakes = _Search(monkeypatch, entries)
    fakes.unembedded = {NS + 1: 40, NS + 2: 1}
    answer = await fakes.search()
    assert [(c.reason, c.state, c.namespaces) for c in answer.coverage] == [
        (app.UNEMBEDDED, "partial", ["notes", "wiki"])
    ]
    assert all("unembedded" not in str(params) for _, params in fakes.sent)
    # Every chunk embedded: nothing named.
    fakes.unembedded = {}
    app.reset()
    assert (await fakes.search()).coverage == []


# A restoring namespace, and one moved to a newer generation.
@pytest.mark.parametrize("changed", [{"state": "restoring"}, {"generation": 2}])
async def test_a_namespace_a_follow_up_no_longer_serves_is_left_out_and_named(
    monkeypatch: pytest.MonkeyPatch, changed: dict[str, Any]
) -> None:
    entry = _entry("docs", NS, 1)
    fakes = _Search(monkeypatch, [entry])
    monkeypatch.setattr(vector_leg, "keep", lambda shards: 1)
    fakes.follow_placed[NS] = _placed(entry, **changed)
    answer = await fakes.search()
    assert ("follow_up", 1) in fakes.done and fakes.resolved == 1
    assert [(c.reason, c.namespaces) for c in answer.coverage] == [
        ("namespace_unavailable", ["docs"])
    ]


async def test_a_later_stage_keeps_its_floor_when_the_stages_after_it_seem_slower(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The process timed its rescoring and pages far past the budget: the candidates still
    get half the time left, and answer."""
    fakes = _Search(monkeypatch, [_entry("docs", NS, 1)])
    monkeypatch.setitem(OP_SHAPE_BUDGETS_P99_MS[app.OP], app.ONE, 400)
    monkeypatch.setattr(settings, "content_hedge_min_samples", 3)
    monkeypatch.setattr(app, "_fresh_client", _no_hedge)
    for stage in (app.Stage.RESCORING, app.Stage.PAGE):
        _staged(app.ONE, stage, 10.0, 10.0, 10.0)
    fakes.delays[1] = 0.05
    answer = await fakes.search()
    assert answer.answered == 1
    # With a floor of 1%, the cut-off passes before the statement answers.
    monkeypatch.setattr(settings, "content_stage_floor_share", 0.01)
    for stage in (app.Stage.RESCORING, app.Stage.PAGE):
        _staged(app.ONE, stage, 10.0, 10.0, 10.0)
    answer = await fakes.search()
    assert answer.answered == 0 and _reasons(answer) == [("deadline", "partial")]


async def test_an_early_page_answers_once_each_shard_passed_its_p95_marked_partial(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fakes = _Search(monkeypatch, [_entry("docs", NS, 1), _entry("more", NS + 1, 2)])
    monkeypatch.setattr(settings, "content_hedge_min_samples", 3)
    for shard in (1, 2):
        _timed(shard, app.CANDIDATES, 0.01, 0.01, 0.01)
    # No hedge connection: the slow shard's statement runs on alone.
    monkeypatch.setattr(app, "_fresh_client", _no_hedge)
    fakes.delays[2] = 5.0
    answer = await fakes.search(early=True)
    assert answer.answered == 1
    assert _reasons(answer) == [("not_ready", "partial")]
    # Asked again once the shard answers, the page is complete.
    fakes.delays[2] = 0.0
    answer = await fakes.search(early=True)
    assert (answer.answered, answer.coverage) == (2, [])


async def test_an_early_page_waits_for_a_shard_this_process_has_not_timed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Shard 2, never timed, answers in 50 ms, past shard 1's p95: early pages wait for it
    until it is timed enough, then go by its own p95."""
    fakes = _Search(monkeypatch, [_entry("docs", NS, 1), _entry("more", NS + 1, 2)])
    monkeypatch.setattr(settings, "content_hedge_min_samples", 3)
    monkeypatch.setattr(app, "_fresh_client", _no_hedge)
    _timed(1, app.CANDIDATES, 0.01, 0.01, 0.01)
    fakes.delays[2] = 0.05
    for _ in range(3):
        answer = await fakes.search(early=True)
        assert (answer.answered, answer.coverage) == (2, [])
    assert _p(2, app.CANDIDATES, least=3) is not None
    fakes.delays[2] = 5.0
    answer = await fakes.search(early=True)
    assert answer.answered == 1 and _reasons(answer) == [("not_ready", "partial")]


async def _no_hedge(shard: int) -> Any:
    raise BackendUnavailableError("no hedge")


async def test_a_moved_namespace_is_resolved_again_once_and_twice_refuses(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    entry = _entry("docs", NS, 1)
    fakes = _Search(monkeypatch, [entry])
    fakes.placed[NS] = _placed(entry, generation=2)
    with pytest.raises(BackendUnavailableError):
        await fakes.search()
    assert fakes.resolved == 2
    # A restoring namespace is left out and named.
    fakes.placed[NS] = _placed(entry, state="restoring")
    answer = await fakes.search()
    assert [(c.reason, c.namespaces) for c in answer.coverage] == [
        ("namespace_unavailable", ["docs"])
    ]


async def test_a_namespace_its_shard_does_not_serve_sends_no_candidate_and_is_named(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    entries = [_entry("docs", NS, 1), _entry("more", NS + 1, 1)]
    fakes = _Search(monkeypatch, entries)
    fakes.placed[NS + 1] = _placed(entries[1], state="restoring")
    rescored: list[int] = []

    async def rescore(client: Any, org_id: int, part: Any, q: Any, **kw: Any) -> list[Rescored]:
        rescored.extend(c.ns_id for c in part)
        return [Rescored(c, 0.5, False, 0) for c in part]

    monkeypatch.setattr(vector_codes, "rescore", rescore)
    answer = await fakes.search()
    assert rescored == [NS]
    assert [(c.reason, c.namespaces) for c in answer.coverage] == [
        ("namespace_unavailable", ["more"])
    ]


async def test_a_restricted_reader_reads_the_planners_widened_ranges(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fakes = _Search(monkeypatch, [_entry("docs", NS, 1)])
    # A term's read at either share is part of its 50,000 postings.
    monkeypatch.setattr(settings, "knowledge_content_lexical_postings_per_term", 1000)
    fakes.lists[NS] = 50_000

    async def cut_of(share: float) -> int:
        fakes.sent.clear()
        fakes.shares[NS] = share
        app.reset()
        await fakes.search()
        [(_, params)] = fakes.sent
        [(_, _, _, key), *_] = _cut_reads(params)
        return key

    terms = content_bm25.query_terms("alpha beta")
    pairs = content_bm25.query_pairs("alpha beta")
    for share in (1.0, 0.05):
        plan = content_bm25.lexical_plan(_terms(terms, fakes.lists), terms, {NS: share}, pairs)
        [first, *_] = plan.reads
        assert await cut_of(share) == first.key
    assert await cut_of(0.05) > await cut_of(1.0)


async def test_each_namespace_widens_by_the_callers_share_of_it_in_a_plan_made_off_the_loop(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fakes = _Search(monkeypatch, [_entry("docs", NS, 1), _entry("more", NS + 1, 1)])
    monkeypatch.setattr(settings, "knowledge_content_lexical_postings_per_term", 1000)
    fakes.lists.update({NS: 50_000, NS + 1: 50_000})
    # The caller reads all of docs and a fiftieth of more: more alone widens, to the most.
    fakes.shares[NS + 1] = 0.02
    on_loop: list[bool] = []
    lexical_plan = content_bm25.lexical_plan

    def planned(*args: Any, **kw: Any) -> Any:
        on_loop.append(threading.current_thread() is threading.main_thread())
        return lexical_plan(*args, **kw)

    monkeypatch.setattr(content_bm25, "lexical_plan", planned)
    await fakes.search()
    assert on_loop == [False]
    [(_, params)] = fakes.sent
    keys = {ns: key for ns, _, _, key in _cut_reads(params)}
    assert keys[NS + 1] / keys[NS] == pytest.approx(8.0, rel=1e-6)


async def test_an_include_hidden_search_by_an_agent_is_refused_before_any_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fakes = _Search(monkeypatch, [_entry("docs", NS, 1)])
    with pytest.raises(AuthInsufficientError) as refused:
        await fakes.search(include_hidden=True)
    assert refused.value.extra["reason"] == "include_hidden_person_only"
    assert fakes.resolved == 0 and not fakes.sent

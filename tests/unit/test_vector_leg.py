"""A content search's vector leg and its rescoring (server/knowledge/store/vector_codes.py,
server/knowledge/app/vector_leg.py). On clickhouse-local: the leg's code score is
`content_vectors.code_scores` and its rescoring score `content_vectors.dot`; a code row
passes through a bitmap of a principal the caller holds, of principal 0 in an ordinary
namespace, or of a fetch-only group under a source the request shows, and never through a
withheld source's group; a slice with no complete generation reads its untrained list, one
read whole its newest complete generation's rows and no other's, and one that probes the
lists of its best fine centres under its best coarse ones, each centre's newest row; two
serving models of different widths score and rescore in one statement each; the leg, run in
a candidate statement (`content_search.candidate_sql`), reads only the codes, the centres
and the bitmaps of the caller's org, as its query log lists the tables. On fakes: rescoring
runs with the query log's text cut and the keyed-read settings, and over two models each
model's arm runs on its own rows, a setting sent beside the text; the slices' plan runs with
the keyed-read settings; a shard's bound counts every row it returned; rescoring runs in
rounds until the stopping rule holds or the limit, a drained shard counted at its bound and
asked below its last row only when a round may need it, and no round or follow-up starts
past the cut-off; a probe table out of shape is refused.
tests/integration/test_vector_leg_pg.py runs them on ClickHouse and Postgres."""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any
from uuid import UUID

import numpy as np
import pytest
from pydantic import ValidationError

from server.core import ch
from server.insights.domain.analysis import LOG_TEXT_CUT
from server.knowledge.app import vector_leg
from server.knowledge.domain import vector_lists as vl
from server.knowledge.domain.access_groups import (
    NIL_SOURCE,
    PRINCIPAL_ALL,
    PRINCIPAL_NAMESPACE,
    AccessScope,
    BitmapRow,
    HeadTerms,
)
from server.knowledge.domain.content_vectors import code_scores, dot, int8_of, sign_code
from server.knowledge.domain.vector_lists import COARSE, FINE, Candidate, Slice
from server.knowledge.store import content_metering
from server.knowledge.store import content_search as search_store
from server.knowledge.store import vector_codes as store
from server.knowledge.store.content_vectors import unembedded_metric
from server.settings import settings
from server.settings.catalog import PROBE_COARSE_CEILING, KnowledgeSettings, parse_probe_table
from tests.unit import clickhouse_local
from tests.unit.test_access_groups import _content_ddl, _literal

needs_ch = pytest.mark.skipif(clickhouse_local.CLICKHOUSE is None, reason="needs clickhouse")

ORG, NS, MIRROR = 7, 9, 10
DIM = 64
ANA, BOB, ORG_WIDE = b"a" * 16, b"b" * 16, b"o" * 16
SRC = UUID("22222222-2222-4222-8222-222222222222")
WITHHELD = UUID("33333333-3333-4333-8333-333333333333")
SHOWN = UUID("44444444-4444-4444-8444-444444444444")


class Shard:
    """A content shard's search tables on clickhouse-local kept under `path`, as the
    shard's client, recording each statement's settings."""

    TABLES: tuple[str, ...] = (
        "vector_codes",
        "vector_centres",
        "access_principal_groups",
        "vectors",
        "pass_marks",
        "placement",
        "metering",
    )

    def __init__(self, path: Path) -> None:
        self.path = path
        self.sent: list[tuple[str, dict[str, Any] | None]] = []
        clickhouse_local.run(["USE loom", *_content_ddl(*self.TABLES)], "SELECT 1", path=path)

    def run(self, statement: str) -> None:
        clickhouse_local.run(["USE loom", statement], "SELECT 1", path=self.path)

    def insert(self, table: str, rows: Sequence[Mapping[str, Any]]) -> None:
        columns = list(rows[0])
        values = ", ".join("(" + ", ".join(_literal(r[c]) for c in columns) + ")" for r in rows)
        self.run(f"INSERT INTO {table} ({', '.join(columns)}) VALUES {values}")

    async def query_all(
        self, sql: str, params: dict[str, Any] | None = None, settings: dict[str, Any] | None = None
    ) -> list[dict[str, Any]]:
        self.sent.append((sql, settings))
        return clickhouse_local.run(["USE loom"], sql, params, path=self.path, settings=settings)

    async def execute(self, sql: str, params: dict[str, Any] | None = None) -> int:
        self.sent.append((sql, None))
        clickhouse_local.run(["USE loom", sql], "SELECT 1", params, path=self.path)
        return 0


@pytest.fixture
def shard(tmp_path: Path) -> Shard:
    return Shard(tmp_path)


def _doc(n: int) -> bytes:
    return n.to_bytes(16, "big")


def _codes(
    shard: Shard,
    vectors: np.ndarray,
    *,
    first: int = 0,
    list_: int = 0,
    group: int = 1,
    ns: int = NS,
    org: int = ORG,
    model: str = "m",
) -> None:
    """Code rows of doc `first + i` for each of `vectors`, with its vector of record."""
    codes, records = [], []
    for i, v in enumerate(vectors):
        iv = int8_of(v)
        chunk = vl.ChunkVector(_doc(first + i), 100 + first + i, 0, model, iv.values)
        codes.append(store.code_row(org, ns, chunk, list_=list_, group_index=group))
        records.append(
            {
                "org_id": org,
                "ns_id": ns,
                "doc_key": _doc(first + i),
                "content_version": 100 + first + i,
                "chunk": 0,
                "model": model,
                "vector": [int(x) for x in iv.values],
                "scale": iv.scale,
            }
        )
    shard.insert("vector_codes", codes)
    shard.insert("vectors", records)


def _bitmaps(shard: Shard, rows: Sequence[BitmapRow], *, ns: int = NS, org: int = ORG) -> None:
    shard.insert("access_principal_groups", [store.bitmap_row(org, ns, r) for r in rows])


def _wide(shard: Shard, groups: Sequence[int], rows: int, *, ns: int = NS, org: int = ORG) -> None:
    """Namespace-wide groups of source `SRC` at `groups` over `rows` code rows."""
    _bitmaps(
        shard,
        [
            BitmapRow(PRINCIPAL_NAMESPACE, SRC, tuple(groups), rows),
            BitmapRow(PRINCIPAL_ALL, SRC, tuple(groups), rows),
        ],
        ns=ns,
        org=org,
    )


def _scope(
    *principals: bytes, ordinary: Sequence[int] = (NS,), terms: HeadTerms | None = None
) -> AccessScope:
    heads = {ns: terms or HeadTerms() for ns in (NS, MIRROR)}
    return AccessScope(frozenset(principals), heads, frozenset(ordinary))


async def _leg(
    shard: Shard,
    query: np.ndarray | None,
    scope: AccessScope | None = None,
    *,
    slices: Sequence[Slice] = (Slice(NS, "m", 0),),
    keep: int = 100,
    coarse: int = 64,
    org: int = ORG,
    queries: Mapping[str, store.LegQuery] | None = None,
    after: Candidate | None = None,
    shown: Sequence[UUID] = (),
) -> list[Candidate]:
    """The vector leg's rows of a candidate statement over `slices` with no lexical reads,
    run with the settings the leg asks for."""
    if queries is None:
        assert query is not None
        queries = {"m": store.leg_query(query)}
    ns_ids = list(dict.fromkeys(s.ns_id for s in slices))
    sql, params, run_with = search_store.candidate_sql(
        org,
        ns_ids,
        slices,
        queries,
        scope or _scope(ANA),
        [],
        {},
        0.0,
        keep=keep,
        lexical=0,
        coarse=coarse,
        shown=shown,
        after=after,
    )
    client: Any = shard
    return (await search_store.candidates(client, 1, org, sql, params, run_with)).vector


def _docs(found: Sequence[Candidate]) -> set[int]:
    return {int.from_bytes(c.doc_key, "big") for c in found}


# -- scores ----------------------------------------------------------------------------------


@needs_ch
async def test_the_legs_score_is_the_codes_score_and_it_keeps_the_best_past_a_cursor(
    shard: Shard,
) -> None:
    rng = np.random.default_rng(5)
    vectors = rng.normal(size=(300, DIM)).astype(np.float32)
    _codes(shard, vectors)
    _wide(shard, [1], 300)
    codes = np.array([sign_code(int8_of(v).values) for v in vectors], dtype=np.uint64)
    for query in rng.normal(size=(3, DIM)).astype(np.float32):
        scores = code_scores(codes, store.leg_query(query).words)
        best = sorted(range(300), key=lambda i: (-int(scores[i]), i))
        found = await _leg(shard, query, keep=20)
        assert [(int.from_bytes(c.doc_key, "big"), c.code) for c in found] == [
            (i, int(scores[i])) for i in best[:20]
        ]
        after = await _leg(shard, query, keep=20, after=found[-1])
        assert [int.from_bytes(c.doc_key, "big") for c in after] == best[20:40]


@needs_ch
async def test_rescoring_is_the_int8_dot_product_and_a_vector_gone_has_no_answer(
    shard: Shard,
) -> None:
    rng = np.random.default_rng(6)
    vectors = rng.normal(size=(40, DIM)).astype(np.float32)
    _codes(shard, vectors)
    _wide(shard, [1], 40)
    # A vector inserted twice answers once.
    twice = int8_of(vectors[0])
    shard.insert(
        "vectors",
        [
            {
                "org_id": ORG,
                "ns_id": NS,
                "doc_key": _doc(0),
                "content_version": 100,
                "chunk": 0,
                "model": "m",
                "vector": [int(x) for x in twice.values],
                "scale": twice.scale,
                "hidden": 1,
                "hidden_passage": 3,
            }
        ],
    )
    query = rng.normal(size=DIM).astype(np.float32)
    found = await _leg(shard, query, keep=40)
    gone = Candidate(1, NS, "m", _doc(99), 199, 0, 0)
    client: Any = shard
    rescored = await store.rescore(client, ORG, [*found, gone], {"m": store.leg_query(query)})
    assert sorted(r.candidate.key for r in rescored) == sorted(c.key for c in found)
    for r in rescored:
        n = int.from_bytes(r.candidate.doc_key, "big")
        iv = int8_of(vectors[n])
        want = float(dot(query, iv.values[None, :], np.asarray([iv.scale]))[0])
        assert r.score == pytest.approx(want, rel=1e-5, abs=1e-5)
    # The rows of a key are one chunk's, its flags as any one of them holds them.
    assert {(r.hidden, r.hidden_passage) for r in rescored if r.candidate.doc_key == _doc(0)} <= {
        (False, 0),
        (True, 3),
    }


# -- access ----------------------------------------------------------------------------------

# Docs 1 to 6 under groups 1 to 6: 1 names ana, 2 is namespace-wide, 3 names bob, 4 names
# ana under a source a request may withhold, 5 is an org-wide list's fetch-only group of a
# source a request may show, and 6 is namespace-wide under the withheld source.
_ACCESS = [
    BitmapRow(ANA, NIL_SOURCE, (1, 4), 2),
    BitmapRow(PRINCIPAL_NAMESPACE, SRC, (2,), 1),
    BitmapRow(BOB, NIL_SOURCE, (3,), 1),
    BitmapRow(ORG_WIDE, SHOWN, (5,), 1),
    BitmapRow(PRINCIPAL_NAMESPACE, WITHHELD, (6,), 1),
    BitmapRow(PRINCIPAL_ALL, SRC, (1, 2, 3), 3),
    BitmapRow(PRINCIPAL_ALL, WITHHELD, (4, 6), 2),
    BitmapRow(PRINCIPAL_ALL, SHOWN, (5,), 1),
]


def _grouped(shard: Shard, *, ns: int = NS, org: int = ORG) -> np.ndarray:
    vectors = np.random.default_rng(ns + org).normal(size=(6, DIM)).astype(np.float32)
    for i in range(6):
        _codes(shard, vectors[i : i + 1], first=i + 1, group=i + 1, ns=ns, org=org)
    _bitmaps(shard, _ACCESS, ns=ns, org=org)
    return vectors


@needs_ch
async def test_a_code_row_passes_through_a_bitmap_the_caller_reads(shard: Shard) -> None:
    query = _grouped(shard)[0]
    withheld = HeadTerms(copy_sources=frozenset({str(WITHHELD)}))

    async def read(scope: AccessScope, **kw: Any) -> set[int]:
        return _docs(await _leg(shard, query, scope, **kw))

    assert await read(_scope(ANA, ORG_WIDE)) == {1, 2, 4, 6}
    assert await read(_scope(BOB)) == {2, 3, 6}
    # A caller of no principal reads the namespace-wide groups alone.
    assert await read(_scope()) == {2, 6}
    # A fetch-only group counts under a source the request shows.
    assert await read(_scope(ANA, ORG_WIDE), shown=[SHOWN]) == {1, 2, 4, 5, 6}
    assert await read(_scope(BOB), shown=[SHOWN]) == {2, 3, 6}
    # A withheld source's groups never pass, through a principal or the namespace.
    assert await read(_scope(ANA, ORG_WIDE, terms=withheld), shown=[SHOWN]) == {1, 2, 5}
    # In a mirror namespace principal 0's rows pass for no one.
    assert await read(_scope(ANA, ORG_WIDE, ordinary=())) == {1, 4}
    assert await read(_scope(ordinary=())) == set()


@needs_ch
async def test_two_namespaces_read_in_one_statement_each_by_its_bitmaps_and_org_alone(
    shard: Shard,
) -> None:
    query = _grouped(shard)[0]
    _grouped(shard, ns=MIRROR)
    _grouped(shard, org=ORG + 1)
    slices = [Slice(NS, "m", 0), Slice(MIRROR, "m", 0)]
    found = await _leg(shard, query, _scope(ANA), slices=slices)
    assert {(c.ns_id, int.from_bytes(c.doc_key, "big")) for c in found} == {
        (NS, 1),
        (NS, 2),
        (NS, 4),
        (NS, 6),
        (MIRROR, 1),
        (MIRROR, 4),
    }
    # Another org's rows at the same ids never pass, and its own read sees its own.
    words = store.leg_query(query).words
    for c in found:
        vectors = np.random.default_rng(c.ns_id + ORG).normal(size=(6, DIM)).astype(np.float32)
        n = int.from_bytes(c.doc_key, "big") - 1
        code = np.array([sign_code(int8_of(vectors[n]).values)], dtype=np.uint64)
        assert c.code == int(code_scores(code, words)[0])
    other = await _leg(shard, query, _scope(ANA), org=ORG + 1)
    assert _docs(other) == {1, 2, 4, 6}
    with pytest.raises(ValueError, match="serving model"):
        await _leg(shard, query, slices=[Slice(NS, "m", 0), Slice(NS, "n", 0)])


# -- the lists a slice reads -----------------------------------------------------------------


def _centre(
    shard: Shard,
    generation: int,
    level: int,
    i: int,
    direction: np.ndarray,
    *,
    parent: int = 0,
    at: str = "2026-01-01 00:00:00",
    ns: int = NS,
    model: str = "m",
) -> None:
    iv = int8_of(direction)
    row = store.centre_row(
        ORG,
        ns,
        model,
        generation,
        level,
        vl.list_id(generation, i),
        [int(x) for x in iv.values],
        iv.scale,
        1,
        parent=vl.list_id(generation, parent),
    )
    shard.insert("vector_centres", [{**row, "ins_time": at}])


def _complete(shard: Shard, generation: int, lists: int, *, ns: int = NS, model: str = "m") -> None:
    shard.insert("vector_centres", [store.complete_row(ORG, ns, model, generation, lists, 10)])


def _unit(*weights: tuple[int, float]) -> np.ndarray:
    v = np.zeros(DIM, dtype=np.float32)
    for axis, w in weights:
        v[axis] = w
    return v


@needs_ch
async def test_a_slice_read_whole_reads_its_newest_complete_generation_or_its_untrained_list(
    shard: Shard,
) -> None:
    rng = np.random.default_rng(7)
    query = rng.normal(size=DIM).astype(np.float32)
    _wide(shard, [1], 40)
    _codes(shard, rng.normal(size=(5, DIM)).astype(np.float32), first=0, list_=vl.UNTRAINED_LIST)
    # The first training's generation, its rows coded while it trains.
    _codes(shard, rng.normal(size=(5, DIM)), first=10, list_=vl.list_id(1, 0))
    _centre(shard, 1, FINE, 0, query)
    assert _docs(await _leg(shard, query)) == set(range(5))
    _complete(shard, 1, 1)
    assert _docs(await _leg(shard, query)) == set(range(10, 15))
    # Generation 255, then generation 1 after the wrap: 1 is the newer.
    _codes(shard, rng.normal(size=(5, DIM)), first=20, list_=vl.list_id(255, 0))
    _centre(shard, 255, FINE, 0, query)
    _complete(shard, 255, 1)
    assert _docs(await _leg(shard, query)) == set(range(10, 15))
    # A slice the plan sends to probe with no complete generation reads its untrained list.
    probing, both = [Slice(MIRROR, "m", 4)], _scope(ANA, ordinary=(NS, MIRROR))
    assert await _leg(shard, query, both, slices=probing) == []
    _codes(shard, rng.normal(size=(3, DIM)), first=30, ns=MIRROR)
    _wide(shard, [1], 3, ns=MIRROR)
    assert _docs(await _leg(shard, query, both, slices=probing)) == {30, 31, 32}


@needs_ch
async def test_a_slice_that_probes_reads_its_best_fine_lists_under_its_best_coarse_lists(
    shard: Shard,
) -> None:
    _wide(shard, [1], 24)
    # Fine lists 0 to 7 along axes 0 to 7, 0-3 under coarse list 0 and 4-7 under 1; three
    # rows a list, near its axis.
    rng = np.random.default_rng(8)
    for i in range(8):
        _centre(shard, 2, FINE, i, _unit((i, 1.0)), parent=i // 4)
        near = _unit((i, 1.0)) + 0.05 * rng.normal(size=(3, DIM)).astype(np.float32)
        _codes(shard, near, first=10 * i, list_=vl.list_id(2, i))
    for j in range(2):
        _centre(shard, 2, COARSE, j, _unit(*((4 * j + k, 1.0) for k in range(4))))
    _complete(shard, 2, 8)
    query = _unit((5, 1.0), (6, 0.5), (0, 0.3))

    async def lists(probes: int, coarse: int) -> set[int]:
        found = await _leg(shard, query, slices=[Slice(NS, "m", probes)], coarse=coarse)
        return {int.from_bytes(c.doc_key, "big") // 10 for c in found}

    assert await lists(1, 1) == {5}
    assert await lists(2, 1) == {5, 6}
    # Only the fine lists under the coarse lists it probes.
    assert await lists(8, 1) == {4, 5, 6, 7}
    assert await lists(3, 2) == {5, 6, 0}
    # A recomputed centre's newest row decides: list 5 moves away from the query.
    _centre(shard, 2, FINE, 5, _unit((3, 1.0)), parent=1, at="2026-01-02 00:00:00")
    assert await lists(1, 1) == {6}


@needs_ch
async def test_two_models_of_two_widths_score_and_rescore_side_by_side(shard: Shard) -> None:
    """Two namespaces of a shard under serving models of different widths, as while one
    changes model: in one statement each model's scores run on its own rows alone, read
    whole and probed, as a `WITH` item of another statement too, and rescored."""
    rng = np.random.default_rng(10)
    widths = {"m": DIM, "w": 3 * DIM}
    vectors = {m: rng.normal(size=(6, d)).astype(np.float32) for m, d in widths.items()}
    for ns, model, first in ((NS, "m", 0), (MIRROR, "w", 10)):
        _codes(shard, vectors[model], first=first, list_=vl.list_id(1, 0), ns=ns, model=model)
        _wide(shard, [1], 6, ns=ns)
        towards = np.ones(widths[model], dtype=np.float32)
        for level in (COARSE, FINE):
            _centre(shard, 1, level, 0, towards, ns=ns, model=model)
        _complete(shard, 1, 1, ns=ns, model=model)
    queries = {m: store.leg_query(rng.normal(size=d)) for m, d in widths.items()}
    scope = _scope(ANA, ordinary=(NS, MIRROR))
    client: Any = shard
    for probes in (0, 1):
        # The candidate statement holds the leg in its `WITH` items, and the leg's
        # settings go with the whole: a SETTINGS clause inside an item does not reach its
        # expressions.
        slices = [Slice(NS, "m", probes), Slice(MIRROR, "w", probes)]
        found = await _leg(shard, None, scope, slices=slices, coarse=1, queries=queries)
        assert _docs(found) == {*range(6), *range(10, 16)}
        for c in found:
            n = int.from_bytes(c.doc_key, "big") % 10
            code = np.array([sign_code(int8_of(vectors[c.model][n]).values)], dtype=np.uint64)
            assert c.code == int(code_scores(code, queries[c.model].words)[0])
    rescored = await store.rescore(client, ORG, found, queries)
    assert len(rescored) == 12
    for r in rescored:
        iv = int8_of(vectors[r.candidate.model][int.from_bytes(r.candidate.doc_key, "big") % 10])
        query = queries[r.candidate.model].vector
        want = float(dot(query, iv.values[None, :], np.asarray([iv.scale]))[0])
        assert r.score == pytest.approx(want, rel=1e-5, abs=1e-5)


@needs_ch
async def test_the_slices_plan_reads_its_generations_mark_and_bitmap_counts(
    shard: Shard,
) -> None:
    _grouped(shard)
    # Generation 2 follows 255 and 1: its lists count.
    for generation, lists in ((255, 3), (1, 4), (2, 6)):
        _complete(shard, generation, lists)
    client: Any = shard
    stats = await store.slice_stats(client, ORG, {NS: "m", MIRROR: "m"}, _scope(ANA))
    assert stats[NS].lists == 6
    # Every code row and the readable ones as the bitmaps count them: ana's 2 and the
    # namespace's 2 of 6.
    assert (stats[NS].rows, stats[NS].readable, stats[NS].raised) == (6, 4, 0)
    assert stats[MIRROR] == vl.SliceStats(MIRROR, "m", 0, 0, 0)
    mirror = await store.slice_stats(client, ORG, {NS: "m"}, _scope(ANA, ordinary=()))
    assert mirror[NS].readable == 2
    mark = {
        "org_id": ORG,
        "ns_id": NS,
        "pass": store.probes_pass("m"),
        "org": "o",
        "namespace": "n",
    }
    shard.insert("pass_marks", [{**mark, "probes": 40}])
    raised = await store.slice_stats(client, ORG, {NS: "m"}, _scope(ANA))
    assert raised[NS].raised == 40
    # A raise is its model's: a slice serving another reads none of it.
    other = await store.slice_stats(client, ORG, {NS: "n"}, _scope(ANA))
    assert other[NS].raised == 0
    shard.insert("pass_marks", [{**mark, "probes": 40, "cleared": 1}])
    cleared = await store.slice_stats(client, ORG, {NS: "m"}, _scope(ANA))
    assert cleared[NS].raised == 0

    # The namespace's count of chunks without a vector under its serving model: the sum of
    # its signed deltas under the count's hour, and none below 0, which a count's drift
    # could leave. A row in another hour is no delta of it.
    def count(ns_id: int, model: str, delta: int) -> dict[str, Any]:
        return content_metering.count_row(ORG, ns_id, "o", "n", unembedded_metric(model), delta)

    elsewhere = {**count(NS, "m", 100), "hour": "2026-01-01 00:00:00"}
    shard.insert(
        "metering",
        [count(NS, "m", 3), count(NS, "m", -1), count(NS, "n", 5), count(MIRROR, "m", -2)]
        + [elsewhere],
    )
    counted = await store.slice_stats(client, ORG, {NS: "m", MIRROR: "m"}, _scope(ANA))
    assert (counted[NS].unembedded, counted[MIRROR].unembedded) == (2, 0)
    assert (await store.slice_stats(client, ORG, {NS: "n"}, _scope(ANA)))[NS].unembedded == 5
    assert all(s == ch.SHARD_KEYED_READ for _, s in shard.sent)


# -- the forced merge ------------------------------------------------------------------------


@needs_ch
async def test_a_codes_partition_is_read_with_its_largest_part_and_merged_into_one(
    shard: Shard,
) -> None:
    rng = np.random.default_rng(9)
    shard.run("SYSTEM STOP MERGES vector_codes")
    for first, n in ((0, 20), (20, 3), (30, 2)):
        _codes(shard, rng.normal(size=(n, DIM)), first=first)
    _codes(shard, rng.normal(size=(4, DIM)), first=50, ns=MIRROR)
    client: Any = shard
    found = await store.code_partitions(client)
    assert found == [
        store.Partition(str(MIRROR), 4, 4, False),
        store.Partition(str(NS), 25, 20, False),
    ]
    shard.run("SYSTEM START MERGES vector_codes")
    await store.merge_partition(client, str(NS))
    assert (await store.code_partitions(client))[1] == store.Partition(str(NS), 25, 25, False)
    merges = [sql for sql, _ in shard.sent if "OPTIMIZE" in sql]
    assert merges == [
        f"/* content:codes_merge */ OPTIMIZE TABLE vector_codes PARTITION ID '{NS}' FINAL"
    ]
    with pytest.raises(ValueError):
        await store.merge_partition(client, "9' SETTINGS x = 1 --")


# -- what the statements read and send -------------------------------------------------------

# A candidate statement with no lexical reads: the leg's codes and centres, the bitmaps and
# their counts, and `placement`.
_LEG_TABLES = {"vector_codes", "vector_centres", "access_principal_groups", "placement"}


# A clickhouse-local configuration that keeps a query log.
_QUERY_LOG = (
    "<clickhouse><query_log><database>system</database><table>query_log</table></query_log>"
    "</clickhouse>"
)


def _tables(config: Path, sql: str, params: dict[str, Any]) -> set[str]:
    """The tables a statement reads, as the query log of its run on a new, empty shard
    lists them: in its `WITH` items, subqueries and joins too. `config` keeps the log."""
    tables = _content_ddl(*Shard.TABLES, "heads", "segments")
    [row] = clickhouse_local.run(
        ["USE loom", *tables, sql, "SYSTEM FLUSH LOGS"],
        "SELECT tables FROM system.query_log WHERE type = 'QueryFinish' AND query_kind = 'Select'",
        params,
        settings={"log_queries": 1},
        config=config,
    )
    return {t.removeprefix("loom.") for t in row["tables"]}


@needs_ch
def test_the_leg_reads_the_codes_centres_and_bitmaps_and_rescoring_the_vectors(
    tmp_path: Path,
) -> None:
    config = tmp_path / "query_log.xml"
    config.write_text(_QUERY_LOG)
    query = store.leg_query(np.ones(DIM, dtype=np.float32))
    slices = [Slice(NS, "m", 0), Slice(MIRROR, "m", 12)]
    sql, params, _ = search_store.candidate_sql(
        ORG,
        [NS, MIRROR],
        slices,
        {"m": query},
        _scope(ANA),
        [],
        {},
        0.0,
        keep=10,
        lexical=0,
        coarse=4,
    )
    assert _tables(config, sql, params) == _LEG_TABLES
    # The check catches a statement that reads a table by key, through a join too.
    for table in ("vectors", "heads", "segments"):
        joined = f" FROM vector_codes AS c LEFT JOIN {table} AS t ON t.doc_key = c.doc_key WHERE"
        planted = sql.replace(" FROM vector_codes WHERE", joined)
        assert _tables(config, planted, params) == {*_LEG_TABLES, table}
    candidate = Candidate(1, NS, "m", _doc(1), 101, 0, 3)
    rescore = store.rescore_sql(ORG, [candidate], {"m": query})
    assert _tables(config, rescore.sql, rescore.params) == {"vectors"}
    assert "WHERE content_version IN" in rescore.sql


class _Client:
    """A shard client recording each statement's settings."""

    def __init__(self, rows: list[dict[str, Any]] | None = None) -> None:
        self.sent: list[tuple[str, dict[str, Any] | None]] = []
        self.rows = rows or []

    async def query_all(
        self, sql: str, params: dict[str, Any], settings: dict[str, Any] | None = None
    ) -> list[dict[str, Any]]:
        self.sent.append((sql, settings))
        return self.rows


async def test_rescoring_cuts_the_logged_text_reads_by_key_and_two_models_set_one_setting() -> None:
    query = {"m": store.leg_query(np.ones(DIM, dtype=np.float32))}
    client: Any = _Client()
    found = Candidate(4, NS, "m", _doc(1), 101, 0, 3)
    await store.rescore(client, ORG, [found], query)
    assert [s for _, s in client.sent] == [{**ch.SHARD_KEYED_READ, **LOG_TEXT_CUT}]
    # Nothing to rescore sends nothing.
    assert await store.rescore(client, ORG, [], query) == []
    assert len(client.sent) == 1
    # A query id goes with the statement, for a hedge to cancel it by.
    await store.rescore(client, ORG, [found], query, query_id="q-1")
    assert client.sent[-1][1] == {**ch.SHARD_KEYED_READ, **LOG_TEXT_CUT, "query_id": "q-1"}
    # One model's leg asks for no setting.
    one = store.leg_parts(ORG, [Slice(NS, "m", 0)], query, readable=[NS], keep=5, coarse=4)
    assert one.settings == {}
    # Two models: each model's arm runs on its rows alone, a setting sent beside the text.
    alone = {"short_circuit_function_evaluation": "force_enable"}
    two = {**query, "w": query["m"]}
    slices = [Slice(NS, "m", 0), Slice(MIRROR, "w", 0)]
    parts = store.leg_parts(ORG, slices, two, readable=[NS, MIRROR], keep=5, coarse=4)
    assert parts.settings == alone and "SETTINGS" not in " ".join([*parts.items, parts.scan])
    await store.rescore(client, ORG, [found, Candidate(4, MIRROR, "w", _doc(2), 102, 0, 3)], two)
    assert client.sent[-1][1] == {**ch.SHARD_KEYED_READ, **alone, **LOG_TEXT_CUT}


# -- the rounds ------------------------------------------------------------------------------


def _returned(shard: int, codes: Sequence[int], *, bound: int | None = None) -> Any:
    found = [Candidate(shard, NS, "m", _doc(shard * 1000 + c), 1, 0, c) for c in codes]
    return vector_leg.ShardCandidates(shard, found, bound, found[-1] if found else None)


async def _unsent(shard: int, part: Sequence[Candidate]) -> list[vl.Rescored]:
    raise AssertionError("the round is recorded, not sent")


def _recorded(rounds: list[list[int]]) -> Any:
    """A round that records its candidates' code scores and rescores each at its code
    score."""

    async def rescore_round(batch: Sequence[Candidate], send: Any) -> list[vl.Rescored]:
        rounds.append([c.code for c in batch])
        return [vl.Rescored(c, float(c.code), False, 0) for c in batch]

    return rescore_round


async def _rounds(
    monkeypatch: pytest.MonkeyPatch,
    shards: Sequence[Any],
    *,
    size: int,
    limit: int,
    least: int = 0,
) -> tuple[list[vl.Rescored], list[list[int]]]:
    """Rescore `shards` where each candidate's int8 score is its code score."""
    monkeypatch.setattr(settings, "content_rescore_round", size)
    monkeypatch.setattr(settings, "content_rescore_limit", limit)
    monkeypatch.setattr(settings, "content_rescore_margin", 0.0)
    rounds: list[list[int]] = []

    monkeypatch.setattr(vector_leg, "rescore_round", _recorded(rounds))
    found = await vector_leg.rescore_rounds(shards, send=_unsent, least=least)
    return found.rescored, rounds


async def test_rescoring_runs_in_rounds_until_the_best_unrescored_cannot_reach_the_tenth(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    shards = [_returned(1, range(30, 15, -1)), _returned(2, range(15, 0, -1))]
    done, rounds = await _rounds(monkeypatch, shards, size=5, limit=100)
    # After 10 the next code score, 20, is below the 10th, 21.
    assert rounds == [[30, 29, 28, 27, 26], [25, 24, 23, 22, 21]]
    assert [r.score for r in done] == [float(c) for c in range(30, 20, -1)]


async def test_rescoring_stops_at_the_limit(monkeypatch: pytest.MonkeyPatch) -> None:
    shards = [_returned(1, range(30, 0, -1))]
    _, rounds = await _rounds(monkeypatch, shards, size=5, limit=7)
    assert rounds == [[30, 29, 28, 27, 26], [25, 24]]


async def test_rescoring_runs_past_the_stopping_rule_until_the_fusion_depth_is_rescored(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    shards = [_returned(1, range(30, 15, -1)), _returned(2, range(15, 0, -1))]
    # The rule alone stops after two rounds; a depth of 12 takes a third.
    _, rounds = await _rounds(monkeypatch, shards, size=5, limit=100, least=12)
    assert rounds == [[30, 29, 28, 27, 26], [25, 24, 23, 22, 21], [20, 19, 18, 17, 16]]
    # The limit still bounds it.
    _, rounds = await _rounds(monkeypatch, shards, size=5, limit=13, least=20)
    assert rounds == [[30, 29, 28, 27, 26], [25, 24, 23, 22, 21], [20, 19, 18]]
    # A depth past the union rescores the union and stops.
    _, rounds = await _rounds(monkeypatch, shards, size=10, limit=100, least=50)
    assert sum(len(r) for r in rounds) == 30


async def test_a_drained_shards_bound_counts_as_its_best_unrescored(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Shard 1 returned its best 10, so the rows it holds past them may score up to 21.
    shards = [_returned(1, range(30, 20, -1), bound=21), _returned(2, range(15, 5, -1))]
    _, rounds = await _rounds(monkeypatch, shards, size=10, limit=100)
    assert len(rounds) == 2
    # Without the bound the first round ends it.
    shards = [_returned(1, range(30, 20, -1)), _returned(2, range(15, 5, -1))]
    _, rounds = await _rounds(monkeypatch, shards, size=10, limit=100)
    assert len(rounds) == 1


async def test_a_drained_shard_is_asked_below_its_last_row_only_when_a_round_may_need_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    asked: list[int] = []

    async def more(s: vector_leg.ShardCandidates) -> Any:
        assert s.last is not None
        asked.append(s.last.code)
        return _returned(s.shard, range(20, 10, -1), bound=11)

    rounds: list[list[int]] = []
    monkeypatch.setattr(settings, "content_rescore_round", 10)
    monkeypatch.setattr(settings, "content_rescore_limit", 100)
    monkeypatch.setattr(settings, "content_rescore_margin", 0.0)
    monkeypatch.setattr(vector_leg, "rescore_round", _recorded(rounds))
    # Shard 1 returned its best 10, which the first round rescores; its unreturned rows
    # may score up to 21, above every candidate the second round would take from shard 2.
    shards = [_returned(1, range(30, 20, -1), bound=21), _returned(2, range(15, 5, -1))]
    found = await vector_leg.rescore_rounds(shards, send=_unsent, more=more)
    assert asked == [21]
    # The second round takes the union's best 10 again, shard 1's new rows among them.
    assert rounds == [list(range(30, 20, -1)), [20, 19, 18, 17, 16, 15, 15, 14, 14, 13]]
    assert not found.cut and [r.score for r in found.rescored][:3] == [30.0, 29.0, 28.0]
    # A shard whose bound is below the round's last candidate is not asked.
    asked.clear()
    rounds.clear()
    shards = [_returned(1, range(30, 20, -1), bound=3), _returned(2, range(25, 5, -1))]
    await vector_leg.rescore_rounds(shards, send=_unsent, more=more)
    assert asked == []


async def test_a_follow_up_reads_past_the_last_row_its_shard_returned(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A shard whose last rows were of a namespace the search does not serve is asked past
    them, not past its last served candidate, and a follow-up that returns nothing ends
    its shard's part."""
    afters: list[int] = []

    async def more(s: vector_leg.ShardCandidates) -> Any:
        assert s.last is not None
        afters.append(s.last.code)
        return vector_leg.ShardCandidates(s.shard, [], None)

    monkeypatch.setattr(settings, "content_rescore_round", 2)
    monkeypatch.setattr(settings, "content_rescore_limit", 100)
    monkeypatch.setattr(settings, "content_rescore_margin", 0.0)
    rounds: list[list[int]] = []
    monkeypatch.setattr(vector_leg, "rescore_round", _recorded(rounds))
    gone = Candidate(1, NS + 1, "m", _doc(7), 1, 0, 8)
    rows = [*_returned(1, [10, 9]).candidates, gone]
    shards = [vector_leg.shard_candidates(1, rows, 3, {NS})]
    await vector_leg.rescore_rounds(shards, send=_unsent, more=more)
    assert afters == [8] and rounds == [[10, 9]]


async def test_rounds_and_follow_ups_past_the_cut_off_are_not_started_and_say_so(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def rescore_round(batch: Any, send: Any) -> Any:
        raise AssertionError("a round started past the cut-off")

    async def more(s: vector_leg.ShardCandidates) -> Any:
        raise AssertionError("a shard was asked for more past the cut-off")

    monkeypatch.setattr(vector_leg, "rescore_round", rescore_round)
    found = await vector_leg.rescore_rounds([_returned(1, [5, 4])], send=_unsent, until=0.0)
    assert found.cut and found.rescored == []
    # A drained shard with the union spent is not asked once the cut-off passed.
    drained = [_returned(1, [], bound=5)]
    found = await vector_leg.rescore_rounds(drained, send=_unsent, more=more, until=0.0)
    assert found.cut and found.rescored == []


async def test_a_round_sends_each_shards_part_by_the_callers_send() -> None:
    sent: list[tuple[int, list[int]]] = []

    async def send(shard: int, part: Sequence[Candidate]) -> list[Any]:
        sent.append((shard, [c.code for c in part]))
        return [vl.Rescored(c, 1.0, False, 0) for c in part]

    batch = [*_returned(2, [5, 3]).candidates, *_returned(1, [4]).candidates]
    found = await vector_leg.rescore_round(batch, send)
    assert sorted(sent) == [(1, [4]), (2, [5, 3])] and len(found) == 3


def test_a_shards_bound_counts_every_row_it_returned_and_its_candidates_the_served() -> None:
    def rows(*found: tuple[int, int, int]) -> list[Candidate]:
        return [Candidate(3, ns, "m", _doc(d), 1, 0, c) for ns, d, c in found]

    got = vector_leg.shard_candidates(3, rows((NS, 1, 9), (NS, 2, 4)), 2, {NS})
    assert (got.bound, [c.code for c in got.candidates]) == (4, [9, 4])
    assert vector_leg.shard_candidates(3, rows((NS, 1, 9)), 2, {NS}).bound is None
    # A chunk's two rows under two groups: the statement filled its keep, and the
    # candidates hold the chunk once.
    got = vector_leg.shard_candidates(3, rows((NS, 1, 9), (NS, 1, 9)), 2, {NS})
    assert (got.bound, len(got.candidates)) == (9, 1)
    # The rows of a namespace the search does not serve count for the bound, which the
    # shard's unreturned rows score at most, and are not candidates; the last row is the
    # cursor a follow-up reads past.
    got = vector_leg.shard_candidates(3, rows((NS, 1, 9), (MIRROR, 2, 6)), 2, {NS})
    assert (got.bound, [c.code for c in got.candidates]) == (6, [9])
    assert got.last is not None and got.last.ns_id == MIRROR
    assert vector_leg.shard_candidates(3, [], 2, {NS}) == vector_leg.ShardCandidates(3, [], None)


# -- the probe table -------------------------------------------------------------------------


def test_the_probe_table_is_refused_out_of_shape() -> None:
    table = parse_probe_table(settings.content_probe_table)
    assert table.coarse == 64 and table.lists[-1] == (1023.0, 123.0)
    good = {
        "lists": [[64, 21]],
        "slope": 0.75,
        "shares": [[1, 1.0]],
        "slices": [[1, 1.0]],
        "coarse": 8,
    }
    assert parse_probe_table(json.dumps(good)).coarse == 8
    assert PROBE_COARSE_CEILING == vl.LISTS_PER_GENERATION
    ceiling = {**good, "coarse": PROBE_COARSE_CEILING}
    assert parse_probe_table(json.dumps(ceiling)).coarse == PROBE_COARSE_CEILING
    bad = [
        {k: v for k, v in good.items() if k != "coarse"},
        {**good, "extra": 1},
        {**good, "lists": []},
        {**good, "lists": [[128, 31], [64, 21]]},
        {**good, "lists": [[64, 0]]},
        {**good, "shares": [[0.1, 1.2], [0.3, 1.0]]},
        {**good, "shares": [[2, 1.0]]},
        {**good, "slices": [[0.5, 1.0]]},
        {**good, "slope": 0},
        {**good, "slope": True},
        {**good, "coarse": 0},
        {**good, "coarse": 1.5},
        # Past the lists a generation holds, and past the UInt32 it is bound as.
        {**good, "coarse": PROBE_COARSE_CEILING + 1},
        {**good, "coarse": 2**32},
        # JSON's NaN and Infinity, which no comparison refuses.
        {**good, "lists": [[64, 21], [128, float("nan")]]},
        {**good, "lists": [[64, float("inf")]]},
        {**good, "slope": float("nan")},
        {**good, "slope": float("inf")},
        {**good, "shares": [[1, 10**400]]},
    ]
    raw = [json.dumps(t) for t in bad]
    # An exponent past a float's range, and no table.
    raw += [json.dumps(good).replace("0.75", "1e999"), ""]
    for table_ in raw:
        with pytest.raises(ValueError):
            parse_probe_table(table_)
        with pytest.raises(ValidationError):
            KnowledgeSettings(content_probe_table=table_)

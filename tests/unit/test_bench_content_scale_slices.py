"""bench/content_scale_slices.py: the truth ranked in batches capped by their queries and
their kept rows, in blocks that hold the queries' copies within the memory bound, each
statement bounded for a full scan, the queries sent as a table that reads back as their
float32 values, read around the cache, and refused when a query ranks short; a reader's
top 10 taken from the ranking by its groups; the slice's fine and coarse lists read; each
query's probe order under its best coarse lists; the records the rig's over the slice's
own lists; the wait for a slice's training to settle; and each content table's compressed
bytes in the slice's partition with its chunks. Fakes stand in for the shard: no server."""

from __future__ import annotations

import json
from collections.abc import Callable
from datetime import datetime
from typing import Any

import numpy as np
import pytest

from bench import content_scale_gates as gates
from bench import content_scale_rig as rig
from bench import content_scale_slices as slices
from server.core import ch, content_directory
from server.knowledge.domain import vector_lists
from server.knowledge.domain.access_groups import AccessScope
from server.knowledge.domain.vector_lists import COARSE, FINE, Generation
from server.knowledge.store import vector_codes as store
from server.settings import settings

MODEL = "m@4"
GENERATION = Generation(MODEL, 1, True, datetime(2026, 1, 1), rows=40, lists=3)


class FakeShard:
    """A shard client whose statements `answer` answers, each one kept with its settings,
    its tables and the statement bound it ran under; a table of queries is passed to
    `answer` read back as `qs`."""

    def __init__(self, answer: Callable[[str, dict[str, Any]], list[dict[str, Any]]]) -> None:
        self.answer = answer
        self.calls: list[tuple[str, dict[str, Any], dict[str, Any] | None]] = []
        self.tables: list[Any] = []
        self.bounds: list[float] = []

    async def query_all(
        self,
        sql: str,
        params: dict[str, Any] | None = None,
        settings: dict[str, Any] | None = None,
        external_data: Any = None,
    ) -> list[dict[str, Any]]:
        self.calls.append((sql, dict(params or {}), settings))
        self.tables.append(external_data)
        self.bounds.append(ch.class_timeout_s(ch.statement_class(sql)))
        given = dict(params or {})
        if external_data is not None:
            given["qs"] = _read_back(external_data)
        return self.answer(sql, given)


def _read_back(external: Any) -> list[list[float]]:
    """The queries of a truth statement's table, parsed as ClickHouse parses its text into
    Float32 values, in their places."""
    [table] = external.files
    assert (table.name, table.fmt, table.structure) == (
        "ladder_queries",
        "TabSeparated",
        "i UInt32,v Array(Float32)",
    )
    rows = [line.split("\t") for line in table.data.decode().splitlines()]
    assert [int(i) for i, _ in rows] == list(range(len(rows)))
    return [np.asarray(v.strip("[]").split(","), dtype=np.float32).tolist() for _, v in rows]


def _entry() -> content_directory.Entry:
    return content_directory.Entry(
        "o", "n", 7, 9, (), "active", 1, writer_buckets=1, models=(MODEL,)
    )


def _centres(ids: list[int], values: list[list[int]]) -> vector_lists.Centres:
    return vector_lists.Centres(
        GENERATION.generation,
        np.asarray(ids, dtype=np.uint32),
        np.asarray(values, dtype=np.int8).reshape(len(ids), -1),
        np.full(len(ids), 1 / 127, dtype=np.float32),
    )


def _lists(rows: dict[int, int], parents: list[int] | None = None) -> slices.Lists:
    """The lists of `rows`, under one coarse list or each under its own of `parents`."""
    first, _ = store.generation_range(GENERATION.generation)
    ids = sorted(rows)
    assert all(i >= first for i in ids)
    fine = _centres(ids, [[127, 0], [0, 127], [90, 90]][: len(ids)])
    parents = parents or [0] * len(ids)
    coarse = _centres(
        [first + j for j in range(max(parents) + 1)], [[0, 127], [127, 0]][: max(parents) + 1]
    )
    return slices.Lists(GENERATION, fine, coarse, np.asarray(parents, dtype=np.int64), rows)


def _ranked(lists: list[int], groups: list[int]) -> slices.Ranked:
    scores = np.arange(len(lists), 0, -1, dtype=np.float32)
    return slices.Ranked(scores, np.asarray(lists, np.uint32), np.asarray(groups, np.uint32))


def test_a_reader_is_ranked_four_times_its_top_over_its_share() -> None:
    assert slices.depth_for(1.0) == 40
    assert slices.depth_for(0.001) == 40_000
    assert slices.depth_for(10.0) == rig.TOP


@pytest.mark.parametrize(("queries_cap", "kept"), [(100, 4), (2, 1000)])
async def test_top_rows_ranks_queries_in_batches_within_the_kept_rows_and_the_query_cap(
    monkeypatch, queries_cap, kept
) -> None:
    monkeypatch.setattr(slices, "TRUTH_QUERIES", queries_cap)
    # The rows kept a stream: each of the statement's streams ranks the whole batch.
    monkeypatch.setattr(slices, "KEPT_ROWS", kept * slices.TRUTH_THREADS)
    first, last = store.generation_range(GENERATION.generation)

    def answer(sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        return [
            {"qi": qi, "score": q[0] - r, "list": first + r, "group_index": r}
            for qi, q in enumerate(params["qs"])
            for r in range(params["depth"])
        ]

    shard = FakeShard(answer)
    queries = np.asarray([[q, 0.0] for q in range(5)], dtype=np.float32)

    found = await slices.top_rows(shard, _entry(), _lists({first: 2, first + 1: 2}), queries, 2)

    # Two queries a batch, by the kept rows at depth 2 or by the cap.
    assert [len(_read_back(t)) for t in shard.tables] == [2, 2, 1]
    # Each statement scans the slice whole, past the read class's bound.
    assert shard.bounds == [slices.SCAN_S] * 3
    for (sql, params, run), size in zip(shard.calls, [2, 2, 1], strict=True):
        assert sql == slices.top_rows_sql(size)
        assert params == {
            "org_id": 7,
            "ns_id": 9,
            "model": MODEL,
            "depth": 2,
            "first": first,
            "last": last,
        }
        assert run == {**store.TRUTH_READ, "max_threads": slices.TRUTH_THREADS}
    assert [r.scores.tolist() for r in found] == [[q, q - 1] for q in range(5)]
    assert all(r.lists.tolist() == [first, first + 1] for r in found)
    assert all(r.groups.tolist() == [0, 1] for r in found)


@pytest.mark.parametrize("depth", [rig.TOP, slices.depth_for(0.001)])
async def test_a_truth_batch_holds_a_few_dozen_queries_at_any_depth(depth) -> None:
    first, _ = store.generation_range(GENERATION.generation)

    def answer(sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        return [
            {"qi": qi, "score": -float(r), "list": first, "group_index": 0}
            for qi in range(len(params["qs"]))
            for r in range(rig.TOP)
        ]

    shard = FakeShard(answer)
    queries = np.zeros((100, 2), dtype=np.float32)

    await slices.top_rows(shard, _entry(), _lists({first: rig.TOP}), queries, depth)

    sizes = [len(_read_back(t)) for t in shard.tables]
    assert sum(sizes) == 100
    assert max(sizes) <= slices.TRUTH_QUERIES <= 40
    # Every stream ranks the whole batch.
    assert max(sizes) * depth * slices.TRUTH_THREADS <= slices.KEPT_ROWS
    assert max(sizes) == (32 if depth == rig.TOP else 10)


def test_a_truth_statement_scores_each_query_as_a_constant_and_copies_none_into_a_row() -> None:
    sql = slices.top_rows_sql(3)

    assert "arrayMap" not in sql
    assert "groupArray(" not in sql
    assert "arrayZip(range(3), [" in sql
    for i in range(3):
        assert f"dotProduct(vector, (SELECT v FROM ladder_queries WHERE i = {i})) * scale" in sql
    assert "WHERE i = 3" not in sql


def test_the_queries_table_reads_back_as_their_float32_values() -> None:
    rng = np.random.default_rng(3)
    queries = (rng.standard_normal((6, 1024)) * 10.0 ** rng.integers(-8, 3, (6, 1024))).astype(
        np.float32
    )

    back = np.asarray(_read_back(slices.query_table(queries)), dtype=np.float32)

    assert np.array_equal(back, queries)


async def test_lists_hold_each_fine_lists_coarse_list_and_rows() -> None:
    first, _ = store.generation_range(GENERATION.generation)
    fine = [(first, [127, 0]), (first + 1, [0, 127]), (first + 2, [90, 90])]
    coarse = [(first, [0, 127]), (first + 1, [127, 0])]
    parent = {first: first + 1, first + 1: first, first + 2: first + 1}

    def answer(sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        if "content:vector_centres" in sql:
            found = fine if params["level"] == FINE else coarse
            return [{"list": x, "centre": c, "scale": 1 / 127} for x, c in found]
        if "content:centre_layout" in sql:
            return [{"level": FINE, "list": x, "parent": parent[x], "dim": 2} for x, _ in fine] + [
                {"level": COARSE, "list": x, "parent": 0, "dim": 2} for x, _ in coarse
            ]
        assert "content:ladder_list_rows" in sql
        return [{"list": first, "rows": 5}, {"list": first + 2, "rows": 11}]

    shard = FakeShard(answer)
    lists = await slices.lists_of(shard, 7, 9, MODEL, GENERATION)

    # The list count reads the slice's code rows whole, past the read class's bound.
    [count] = [i for i, (sql, _, _) in enumerate(shard.calls) if "ladder_list_rows" in sql]
    assert shard.bounds[count] == slices.SCAN_S
    assert lists.centres.lists.tolist() == [first, first + 1, first + 2]
    assert lists.coarse.lists.tolist() == [first, first + 1]
    assert lists.parents.tolist() == [1, 0, 1]
    assert lists.sizes.tolist() == [5.0, 0.0, 11.0]
    assert lists.total == 16
    parent[first + 2] = first + 5
    with pytest.raises(RuntimeError, match="coarse list it does not hold"):
        await slices.lists_of(FakeShard(answer), 7, 9, MODEL, GENERATION)


async def test_top_rows_refuses_a_query_ranked_short_of_the_rows_coded(monkeypatch) -> None:
    first, _ = store.generation_range(GENERATION.generation)

    def answer(sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        return [{"qi": 0, "score": 1.0, "list": first, "group_index": 0}]

    queries = np.zeros((2, 2), dtype=np.float32)

    with pytest.raises(RuntimeError, match=r"queries \[1\]"):
        await slices.top_rows(FakeShard(answer), _entry(), _lists({first: 1}), queries, 5)
    one = np.zeros((1, 2), dtype=np.float32)
    [found] = await slices.top_rows(FakeShard(answer), _entry(), _lists({first: 1}), one, 5)
    assert found.lists.tolist() == [first]
    with pytest.raises(RuntimeError):
        await slices.top_rows(FakeShard(answer), _entry(), _lists({first: 3}), one, 5)


def test_a_readers_top_is_the_first_ten_of_its_groups() -> None:
    groups = [i % 3 for i in range(30)]
    ranked = _ranked([0] * 30, groups)

    assert slices.readable_top(ranked, None).tolist() == list(range(10))
    assert (
        slices.readable_top(ranked, {0, 2}).tolist()
        == [i for i in range(30) if groups[i] != 1][:10]
    )
    assert slices.readable_top(ranked, {1}).tolist() == list(range(1, 30, 3))
    assert slices.readable_top(_ranked([0] * 20, groups[:20]), {1}) is None
    assert slices.readable_top(_ranked([0] * 9, groups[:9]), None) is None


def test_records_are_the_rigs_over_the_slices_lists() -> None:
    first, _ = store.generation_range(GENERATION.generation)
    lists = _lists({first: 5, first + 1: 7, first + 2: 11})
    queries = np.asarray([[1.0, 0.0], [0.0, 1.0]], dtype=np.float32)
    ranked = [
        _ranked([first + i % 3 for i in range(20)], [i % 2 for i in range(20)]),
        _ranked([first + 1] * 20, [0] * 20),
    ]
    orders = slices.orders(lists, queries)

    found = slices.records(lists, orders, ranked, {0})

    truth = [np.asarray([i % 3 for i in range(0, 20, 2)]), np.asarray([1] * 10)]
    sizes = np.asarray([5.0, 7.0, 11.0])
    want = rig.probe_records(orders, sizes, truth, reach=slices.REACH)
    assert found is not None
    assert np.array_equal(found, want)
    assert slices.records(lists, orders, ranked, {1}) is None
    assert slices.records(lists, orders, ranked, None) is not None


def test_a_query_probes_the_lists_under_its_best_coarse_lists(monkeypatch) -> None:
    first, _ = store.generation_range(GENERATION.generation)
    # Lists 0 and 2 under coarse list 1, list 1 under coarse list 0.
    lists = _lists({first: 5, first + 1: 7, first + 2: 11}, parents=[1, 0, 1])
    queries = np.asarray([[1.0, 0.0], [0.0, 1.0]], dtype=np.float32)
    table = json.loads(settings.content_probe_table)
    monkeypatch.setattr(settings, "content_probe_table", json.dumps({**table, "coarse": 1}))

    orders = slices.orders(lists, queries)

    want = rig.probe_orders(lists.centres.vectors, queries, lists.parents, lists.coarse.vectors, 1)
    assert [o.tolist() for o in orders] == [o.tolist() for o in want]
    assert [o.tolist() for o in orders] == [[0, 2], [1]]


async def test_readable_groups_read_the_servers_bitmap() -> None:
    shard = FakeShard(lambda sql, params: [{"groups": [5, 2]}])
    scope = AccessScope(frozenset({b"p"}), ordinary=frozenset({9}))

    assert await slices.readable_groups(shard, 7, 9, scope) == {2, 5}

    [(sql, params, _)] = shard.calls
    want: dict[str, Any] = {"org_id": 7}
    [item] = store.readable_sql(want, scope, [9])
    assert sql == f"WITH {item} SELECT bitmapToArray(_r0) AS groups"
    assert params == want


def _settling(
    monkeypatch: pytest.MonkeyPatch, states: list[tuple[list[Generation], dict[Any, int]]]
) -> list[float]:
    """The store's generations and code rows read in `states`' order, the last kept; the
    sleeps taken."""
    at = iter(states)
    current: list[tuple[list[Generation], dict[Any, int]]] = []

    async def generations(client, org_id, ns_id):
        current[:] = [next(at, current[0] if current else states[-1])]
        return current[0][0]

    async def slice_rows(client, org_id, ns_id):
        return current[0][1]

    slept: list[float] = []

    async def sleep(seconds: float) -> None:
        slept.append(seconds)

    monkeypatch.setattr(store, "generations", generations)
    monkeypatch.setattr(store, "slice_rows", slice_rows)
    monkeypatch.setattr(slices.asyncio, "sleep", sleep)
    monkeypatch.setattr(settings, "content_exhaustive_rows", 10)
    monkeypatch.setattr(settings, "content_retrain_growth", 4.0)
    return slept


async def test_a_slice_settles_once_no_training_runs_or_is_due(monkeypatch) -> None:
    building = Generation(MODEL, 2, False, datetime(2026, 1, 1))
    slept = _settling(
        monkeypatch,
        [
            ([], {(MODEL, 0): 50}),  # untrained and due
            ([GENERATION, building], {(MODEL, 1): 50}),  # a training running
            ([GENERATION], {(MODEL, 1): 160}),  # due again at 4x the trained rows
            ([GENERATION], {(MODEL, 1): 150}),
        ],
    )

    assert await slices.settled(FakeShard(lambda *_: []), 7, 9, MODEL, 3600.0) == GENERATION
    assert slept == [slices.SETTLE_POLL_S] * 3


async def test_a_slice_settles_once_its_earlier_generations_code_rows_are_deleted(
    monkeypatch,
) -> None:
    slept = _settling(
        monkeypatch,
        [
            # The training wrote its complete row; its last step deletes generation 0's
            # rows, and another model's rows are not the slice's space.
            ([GENERATION], {(MODEL, 0): 50, (MODEL, 1): 50, ("other", 0): 9}),
            ([GENERATION], {(MODEL, 1): 50, ("other", 0): 9}),
        ],
    )

    assert await slices.settled(FakeShard(lambda *_: []), 7, 9, MODEL, 3600.0) == GENERATION
    assert slept == [slices.SETTLE_POLL_S]


async def test_a_slice_below_the_exhaustive_threshold_or_past_the_wait_is_refused(
    monkeypatch,
) -> None:
    _settling(monkeypatch, [([], {(MODEL, 0): 5})])
    with pytest.raises(RuntimeError, match="below the exhaustive threshold"):
        await slices.settled(FakeShard(lambda *_: []), 7, 9, MODEL, 3600.0)

    _settling(monkeypatch, [([], {(MODEL, 0): 50})])
    with pytest.raises(RuntimeError, match="did not settle in -1 s"):
        await slices.settled(FakeShard(lambda *_: []), 7, 9, MODEL, -1.0)


async def test_parts_count_the_code_rows_partition_of_the_slice() -> None:
    shard = FakeShard(lambda sql, params: [{"parts": 4}])

    assert await slices.parts(shard, 9) == 4
    assert shard.calls[0][1] == {"ns_id": 9}


async def test_table_bytes_give_each_content_tables_live_rows_of_the_slice_and_their_bytes() -> (
    None
):
    def answer(sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        return (
            [{"rows": 30, "bytes": 9000}]
            if params["table"] == "vectors"
            else [{"rows": 0, "bytes": 0}]
        )

    shard = FakeShard(answer)

    found = await slices.table_bytes(shard, 7, 9)

    assert found == {
        **{t: {"bytes": 0, "rows": 0} for t in gates.BYTES_TABLES},
        "vectors": {"bytes": 9000, "rows": 30},
    }
    assert [params for _, params, _ in shard.calls] == [
        {"org_id": 7, "ns_id": 9, "table": t} for t in gates.BYTES_TABLES
    ]
    # Each reads the slice's rows of its table whole.
    assert shard.bounds == [slices.SCAN_S] * len(gates.BYTES_TABLES)
    for (sql, _, _), table in zip(shard.calls, gates.BYTES_TABLES, strict=True):
        # The slice's live rows of each part of its partition, against the rows the part
        # counts, a delete's masked rows among them.
        assert f"count() AS n FROM {table} WHERE org_id = {{org_id:UInt64}}" in sql
        assert "_partition_id = toString({ns_id:UInt64} % 64)" in sql
        assert "sum(c.n * p.bytes / p.rows)" in sql

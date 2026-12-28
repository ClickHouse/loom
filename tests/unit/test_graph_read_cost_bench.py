"""bench/graph_read_cost.py: the fixture rows, the report and the bar."""

from __future__ import annotations

import functools
import time
from collections.abc import Iterator
from datetime import datetime
from typing import Any

import httpx
import pytest

from bench import graph_read_cost as grc
from server.core.hashing import sha256_value_json
from server.memory.app import projections
from server.memory.domain.graph_quality import canonical_entity_text, canonical_relation
from server.memory.store import entity_type_rows
from server.memory.store import rows as memory_rows
from server.memory.store.inserts import check_memory_rows
from tests.unit.clock_fake import ManualClock

NOW = datetime(2030, 1, 1, 12, 0, 0)
SMALL = grc.Fixture("hub-test", rows=1000, relations=1)
WIDE = grc.Fixture("relations-test", rows=1000, relations=10)
TYPED = grc.Fixture("typed-test", rows=1000, relations=0, typed=True)


@functools.cache
def _built(fixture: grc.Fixture) -> dict[str, list[dict[str, Any]]]:
    return grc.fixture_rows(fixture, "acme", range(fixture.rows), now=NOW)


def test_the_fixture_rows_are_built_by_the_servers_row_builders(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # A row dict written by hand in the harness is not counted here and fails the totals.
    calls: dict[str, int] = {}

    def counted(module: Any, name: str) -> None:
        real = getattr(module, name)

        def call(*args: Any, **kwargs: Any) -> Any:
            calls[name] = calls.get(name, 0) + 1
            return real(*args, **kwargs)

        monkeypatch.setattr(module, name, call)

    for name in ("entity_edge_row", "edge_row_link", "entity_triple_row", "triple_row_link"):
        counted(projections, name)
    for name in ("build_first_version_row", "build_revision_row", "build_memory_version_row"):
        counted(memory_rows, name)
    counted(memory_rows, "search_document_row")

    built = _built.__wrapped__(WIDE)

    assert calls["entity_edge_row"] == len(built["loom.entity_edges"])
    assert calls["edge_row_link"] == len(built["loom.entity_edge_rows"])
    assert calls["entity_triple_row"] == len(built["loom.entity_triples"])
    assert calls["triple_row_link"] == len(built["loom.entity_triple_rows"])
    assert calls["build_first_version_row"] == WIDE.rows
    assert calls["build_revision_row"] == WIDE.rows // 10
    # Every version goes through the version builder: the first, a revision, a tombstone.
    assert calls["build_memory_version_row"] == WIDE.rows + 2 * (WIDE.rows // 10)
    assert calls["search_document_row"] == len(built["loom.memory_embeddings"])
    check_memory_rows(built["loom.memory"])
    # Every row is the namespace's own, and its names are the ones a write stores.
    for table, rows in built.items():
        assert rows, table
        assert {(r["org"], r["namespace"]) for r in rows} == {("acme", WIDE.name)}, table
    for triple in built["loom.entity_triples"][::97]:
        assert canonical_entity_text(triple["subject"]) == triple["subject"]
        assert canonical_entity_text(triple["object"]) == triple["object"]
        assert canonical_relation(triple["relation"]).verb == triple["relation"]


def test_a_fixture_holds_its_pairs_relations_and_hub() -> None:
    hub, wide = _built(SMALL), _built(WIDE)

    pairs = {(r["entity_a"], r["entity_b"]) for r in hub["loom.entity_edges"]}
    assert len(pairs) == SMALL.rows
    assert all(a <= b for a, b in pairs)
    with_hub = [pair for pair in pairs if grc.HUB in pair]
    assert len(with_hub) == SMALL.rows // 10
    # The hub's pairs are with entities of its own: a read from another entity never
    # reaches the hub, so what it reads does not grow with the namespace.
    assert all(a.startswith("h") and b == grc.HUB for a, b in with_hub)
    assert {a for a, _ in with_hub}.isdisjoint({grc.entity(i) for i in range(SMALL.entities)})
    triples = {(r["subject"], r["relation"], r["object"]) for r in wide["loom.entity_triples"]}
    assert len(triples) == WIDE.rows * 10
    # A link names a value of a row of the fixture, and every fact has one.
    values = {(r["memory_id"], r["content_sha256"]) for r in wide["loom.memory"]}
    links = wide["loom.entity_triple_rows"]
    assert {(r["memory_id"], r["content_sha256"]) for r in links} <= values
    assert {(r["subject"], r["relation"], r["object"]) for r in links} == triples
    assert {(r["entity_a"], r["entity_b"]) for r in hub["loom.entity_edge_rows"]} == pairs


def test_a_tenth_of_the_rows_are_tombstoned_and_a_tenth_revised() -> None:
    built = _built(SMALL)
    by_key: dict[str, list[dict[str, Any]]] = {}
    for row in built["loom.memory"]:
        by_key.setdefault(row["memory_key"], []).append(row)

    assert len(by_key) == SMALL.rows
    heads = {key: max(rows, key=lambda r: r["version"]) for key, rows in by_key.items()}
    tombstoned = {key for key, head in heads.items() if head["tombstoned_at"] is not None}
    revised = {key for key, rows in by_key.items() if len(rows) == 2} - tombstoned
    assert len(tombstoned) == SMALL.rows // 10
    assert len(revised) == SMALL.rows // 10
    for key in revised:
        first, second = sorted(by_key[key], key=lambda r: r["version"])
        assert first["memory_id"] == second["memory_id"]
        assert first["content_sha256"] != second["content_sha256"]
        assert second["content_sha256"] == sha256_value_json(second["value"])
    # A tombstone keeps its row's value, and no search document is written for it.
    for key in tombstoned:
        first, second = sorted(by_key[key], key=lambda r: r["version"])
        assert first["content_sha256"] == second["content_sha256"]
    assert {r["memory_key"] for r in built["loom.memory_embeddings"]} == set(heads) - tombstoned
    # The revision states its row's facts again: both values are linked.
    linked = {(r["memory_id"], r["content_sha256"]) for r in built["loom.entity_edge_rows"]}
    assert len(linked) == SMALL.rows + SMALL.rows // 10
    # No entity the reads name loses every row to one state: each of these two has one
    # tombstoned and one revised.
    states = [grc.row_shape(i, SMALL.entities) for i in range(SMALL.rows)]
    for entity in (grc.entity(0), grc.entity(7)):
        mine = [s for s in states if s.first == entity]
        assert sum(s.tombstoned for s in mine) == 1
        assert sum(s.revised for s in mine) == 1


TYPED_SMALL = grc.FIXTURES["typed-small"]


def test_the_typed_fixture_rows_are_built_by_the_servers_row_builders(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a type row is written by hand, or does not name the stored row, value
    and writer it types, which the vote checks it by."""
    calls: list[tuple[Any, ...]] = []
    real = entity_type_rows.type_rows

    def counted(*args: Any, **kwargs: Any) -> Any:
        calls.append(args)
        return real(*args, **kwargs)

    monkeypatch.setattr(entity_type_rows, "type_rows", counted)
    fixture = grc.Fixture("typed-test", rows=1000, relations=0, typed=True)
    built = grc.fixture_rows(fixture, "acme", range(fixture.rows), now=NOW)

    # The type rows first, as a load cut short then holds no row with missing types.
    assert list(built) == list(fixture.tables) and fixture.tables[0] == grc.TYPE_ROWS
    check_memory_rows(built["loom.memory"])
    types = built[grc.TYPE_ROWS]
    assert len(calls) == fixture.rows and len(types) == 4 * fixture.rows
    rows = {r["memory_id"]: r for r in built["loom.memory"]}
    assert len(rows) == fixture.rows
    for t in types:
        row = rows[t["memory_id"]]
        assert (t["org"], t["namespace"]) == ("acme", fixture.name)
        written = (t["content_sha256"], t["agent"], t["user_id"], t["session_id"])
        assert written == (row["content_sha256"], row["agent"], row["user_id"], row["session_id"])
        assert t["memory_key"] == row["memory_key"] and t["entity"] in row["entities"]
        assert t["entity_type"] == grc.entity_type(int(t["entity"][1:]), fixture.entities)
    # Every row is live, and each search document is a typed row's.
    assert all(r["tombstoned_at"] is None for r in rows.values())
    documented = {r["memory_key"] for r in built["loom.memory_embeddings"]}
    assert documented == {f"row/{i:07d}" for i in range(0, fixture.rows, fixture.document_step)}


def test_a_typed_fixture_accepts_forty_types_in_three_levels() -> None:
    assert len(grc.TYPES) == 40
    depth = {name: 0 for name, parent in grc.TYPES.items() if parent is None}
    for name, parent in grc.TYPES.items():
        if parent is not None:
            # A parent is registered before its child.
            assert parent in depth, name
            depth[name] = depth[parent] + 1
    assert sorted(depth.values()) == [0] * 4 + [1] * 12 + [2] * 24
    assert depth[grc.SET_TYPE] == 2 and depth[grc.RANKED_TYPE] == 0
    assert grc.TYPES[grc.TYPES[grc.SET_TYPE] or ""] == grc.RANKED_TYPE
    # A root is accepted with no parent, any other type under its own.
    assert grc.type_body("acme", "typed", grc.RANKED_TYPE, None) == {
        "org": "acme",
        "namespace": "typed",
        "kind": "entity_type",
        "name": grc.RANKED_TYPE,
        "status": "accepted",
    }
    assert grc.type_body("acme", "typed", "customer", "company")["parent_type"] == "company"


def test_typed_small_types_two_million_rows_and_bounds_its_set_type() -> None:
    """Fails when an entity is named by other than four rows, when the set type's
    entities pass the most a leg binds or the root's do not, when they sit together in the
    type rows' key range, whose granules ClickHouse's condition cache would skip once a
    call found them without the type, or when too few search documents name the set type
    for its search to answer."""
    from server.memory.app.type_filter import TYPE_SET_MAX

    n = TYPED_SMALL.entities
    assert (TYPED_SMALL.rows, n) == (500_000, 500_000)
    named = [0] * n
    for i in range(n):
        for index in grc.typed_entities(i, n):
            named[index] += 1
    assert set(named) == {4}
    assert 4 * TYPED_SMALL.rows == 2_000_000
    types = [grc.entity_type(index, n) for index in range(n)]
    leaves = {t: types.count(t) for t in set(types)}
    assert len(leaves) == 24 and leaves[grc.SET_TYPE] == TYPE_SET_MAX
    # A granule of 128 type rows holds 32 entities: about half of them hold one of the
    # type, where the first 10,000 entities would fill 313 granules of 15,625.
    granules = [types[at : at + 32] for at in range(0, n, 32)]
    holding = sum(grc.SET_TYPE in granule for granule in granules)
    assert 0.4 < holding / len(granules) < 0.6
    under_root = {
        t for t, parent in grc.TYPES.items() if grc.TYPES.get(parent or "") == grc.RANKED_TYPE
    }
    assert sum(leaves[t] for t in under_root) > TYPE_SET_MAX
    step = TYPED_SMALL.document_step
    typed_documents = [
        i
        for i in range(0, TYPED_SMALL.rows, step)
        if grc.SET_TYPE in {types[index] for index in grc.typed_entities(i, n)}
    ]
    # Some documents and not all, so the set narrows the legs' pool.
    assert 100 <= len(typed_documents) <= len(range(0, TYPED_SMALL.rows, step)) // 2


def test_the_typed_searches_ask_by_their_type_another_question_each_call() -> None:
    by = {read.name: read for read in grc.reads_of(TYPED_SMALL)}
    bodies = {
        name: [read.body(TYPED_SMALL, c) for c in range(grc.CALLS)] for name, read in by.items()
    }
    assert {b.get("entity_type") for b in bodies["memory.search with no type"]} == {None}
    assert {b["entity_type"] for b in bodies["memory.search by a type set"]} == {grc.SET_TYPE}
    assert {b["entity_type"] for b in bodies["memory.search by a type checked on ranked hits"]} == {
        grc.RANKED_TYPE
    }
    # The same questions with and without a type, a different one each call, naming no
    # entity: a name no ranked row holds would leave the pool empty.
    asked = [b["query"] for b in bodies["memory.search with no type"]]
    assert len(set(asked)) == grc.CALLS
    assert not [q for q in asked if " e0" in q]
    assert all([b["query"] for b in bodies[name]] == asked for name in by)
    assert by["memory.search with no type"].steps == ()
    assert by["memory.search by a type set"].steps == grc.TYPE_STEPS


async def test_a_steps_reads_are_its_tagged_statements_a_request() -> None:
    """Fails when a step's line counts statements of other steps, or its rows and bytes
    are not the mean a request."""
    sent: list[dict[str, Any]] = []

    class _CH:
        async def execute(self, sql: str) -> None:
            return None

        async def query_all(self, sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
            sent.append(params)
            return [
                {"read_rows": 300, "read_bytes": 30, "ms": 40.0},
                {"read_rows": 100, "read_bytes": 10, "ms": 20.0},
            ]

    got = await grc._reads_of(_CH(), "memory.search", ["r1", "r2"], "search.type_set")
    assert got == {"read_rows": 200, "read_bytes": 20, "p50_ms": 20.0, "p95_ms": 40.0}
    assert sent[0]["step"] == "search.type_set" and sent[0]["op"] == "memory.search "
    await grc._reads_of(_CH(), "memory.search", ["r1", "r2"])
    assert sent[1]["step"] == ""


async def test_each_call_on_the_typed_fixture_reads_past_the_condition_cache(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a typed search's call can read the type rows through the query condition
    cache an earlier call filled, which skips the granules that held no entity of the
    type, or when a graph read drops the cache its committed baseline ran with."""
    order: list[str] = []

    class _CH:
        async def execute(self, sql: str) -> None:
            order.append(sql)

        async def query_all(self, sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
            return [{"read_rows": 1_000, "read_bytes": 1_000, "ms": 1.0}]

    def call(http: Any, op: str, body: dict[str, Any]) -> tuple[float, str, dict[str, Any]]:
        order.append("call")
        return 1.0, f"r{len(order)}", {"results": [{}], "rows": [{}]}

    monkeypatch.setattr(grc, "_call", call)
    by_type = grc.reads_of(TYPED_SMALL)[1]
    await grc._measure_one(None, _CH(), "acme", TYPED_SMALL, by_type)  # type: ignore[arg-type]
    drop = "SYSTEM DROP QUERY CONDITION CACHE"
    assert order[: 2 * grc.CALLS] == [drop, "call"] * grc.CALLS
    order.clear()
    hub = grc.FIXTURES["hub-small"]
    await grc._measure_one(None, _CH(), "acme", hub, grc.reads_of(hub)[0])  # type: ignore[arg-type]
    assert order.count("call") == grc.CALLS and drop not in order


def _measure(p50: float, p95: float, read_rows: int) -> dict[str, Any]:
    return {"calls": 50, "p50_ms": p50, "p95_ms": p95, "read_rows": read_rows, "read_bytes": 1}


def _result(over: dict[tuple[str, str], dict[str, Any]] | None = None) -> dict[str, Any]:
    steps = {step: _measure(5.0, 8.0, 100) for step in grc.TYPE_STEPS}
    reads = {
        name: {
            read.name: _measure(10.0, 20.0, 1000) | ({"steps": steps} if read.steps else {})
            for read in grc.reads_of(fixture)
        }
        for name, fixture in grc.FIXTURES.items()
    }
    for (fixture, read), measure in (over or {}).items():
        reads[fixture][read] = measure
    return {"reads": reads}


def test_the_report_names_every_read_and_fixture() -> None:
    assert set(grc.FIXTURES) == {
        "hub-large",
        "relations-large",
        "hub-small",
        "relations-small",
        "typed-small",
    }
    assert grc.FIXTURES["hub-large"].rows == 1_000_000
    assert grc.FIXTURES["relations-large"].rows * grc.FIXTURES["relations-large"].relations == (
        10_000_000
    )
    assert grc.FIXTURES["hub-small"].rows * 10 == grc.FIXTURES["hub-large"].rows
    assert {read.op for read in grc.READS} == {
        "facts.list",
        "facts.related",
        "facts.traverse",
        "facts.path",
        "memory.search",
    }
    assert len(grc.READS) == 12
    assert [read.name for read in grc.reads_of(grc.FIXTURES["typed-small"])] == [
        "memory.search with no type",
        "memory.search by a type set",
        "memory.search by a type checked on ranked hits",
    ]

    table = grc.report(_result())

    for name, fixture in grc.FIXTURES.items():
        for read in grc.READS:
            line = f"| `{read.name}` | `{name}` |"
            # A read runs on the fixtures of its kind alone, and is reported there alone.
            assert (line in table) is (read.typed == fixture.typed), (read.name, name)
    # A typed search's added statements each have a line, which no bar holds.
    judged = grc.report(_result(), _result())
    for step in grc.TYPE_STEPS:
        line = f"| `memory.search by a type set`: `{step}` | `typed-small` | 100 | 1 | 5.0 ms"
        assert f"{line} | 8.0 ms |\n" in table + "\n", step
        assert f"{line} | 8.0 ms |  |" in judged, step
    # A fixture the run left out is named as missing, never as a row of zeros.
    partial = _result()
    del partial["reads"]["hub-large"]
    assert "| `facts.path` | `hub-large` | not run |" in grc.report(partial)


def test_a_read_that_returns_nothing_is_a_harness_error() -> None:
    for read in grc.READS:
        body = read.body(TYPED if read.typed else SMALL, 0)
        assert "org" not in body and "namespace" not in body
        with pytest.raises(grc.HarnessError, match=read.name):
            grc.answered(read, SMALL, {"rows": [], "related": [], "nodes": [], "path": []})
        grc.answered(read, SMALL, {read.found: ["something"]})
    # 50 calls of a walk are 50 walks: no two share the arguments a walk is kept under.
    for read in grc.READS:
        if read.op != "facts.traverse":
            continue
        bodies = [read.body(SMALL, call) for call in range(grc.CALLS)]
        assert len({repr(sorted(body.items())) for body in bodies}) == grc.CALLS, read.name
        # The hub's walks differ by a ceiling above the widest walk, which cuts nothing.
        assert all(body.get("max_nodes", 5000) >= 420 for body in bodies), read.name


@pytest.mark.parametrize("key", ["", "sk-test-not-real"], ids=["without-its-key", "with-it"])
async def test_the_fixture_vectors_refuse_a_hosted_embedder(
    monkeypatch: pytest.MonkeyPatch, key: str
) -> None:
    """Only the fake embedder writes the fixture's vectors: a hosted model is refused with
    its key and without it, where no fake stands in and nothing would embed."""
    from server.embedding import embedder
    from server.settings import settings

    monkeypatch.setattr(settings, "embedding_provider", "")
    monkeypatch.setattr(settings, "embedding_model", "text-embedding-3-large")
    monkeypatch.setattr(embedder, "provider_key", lambda p: key)
    monkeypatch.setattr(embedder.gateway, "keyless", lambda: False)
    monkeypatch.setattr(embedder, "_cached", None)
    with pytest.raises(grc.HarnessError, match="not the fake one"):
        await grc._vectors(["a fact"])


async def test_the_fixture_vectors_are_the_fake_embedders(monkeypatch: pytest.MonkeyPatch) -> None:
    from server.embedding import embedder
    from server.settings import settings

    monkeypatch.setattr(settings, "embedding_provider", "")
    monkeypatch.setattr(settings, "embedding_model", "fake-ngram-16")
    monkeypatch.setattr(settings, "embedding_dim", 16)
    monkeypatch.setattr(embedder, "_cached", None)
    model, vectors = await grc._vectors(["a fact", "another"])
    assert model == "fake-ngram-16"
    assert [len(v) for v in vectors] == [16, 16]


def test_a_read_over_its_bar_is_reported_as_over() -> None:
    baseline = _result()
    assert grc.over_bar(_result(), baseline) == []
    # At the bar is inside it.
    at = _result({("hub-small", "facts.path"): _measure(12.5, 30.0, 1000)})
    assert grc.over_bar(at, baseline) == []

    slow_p50 = _result({("hub-small", "facts.path"): _measure(12.6, 20.0, 1000)})
    assert grc.over_bar(slow_p50, baseline) == [
        "facts.path on hub-small: p50 12.6 ms is over 1.25 times the baseline 10.0 ms"
    ]
    slow_p95 = _result({("relations-large", "facts.related"): _measure(10.0, 30.1, 1000)})
    assert grc.over_bar(slow_p95, baseline) == [
        "facts.related on relations-large: p95 30.1 ms is over 1.5 times the baseline 20.0 ms"
    ]
    # A read filtered by a name is held on the rows it adds to the baseline's; one that
    # reads the namespace may add any number.
    by_name = next(read.name for read in grc.READS if read.by_name)
    whole = next(read.name for read in grc.READS if not read.by_name)
    grown = _result(
        {
            ("relations-large", by_name): _measure(10.0, 20.0, 1000 + 2 * grc.GRANULE_ROWS + 1),
            ("relations-large", whole): _measure(10.0, 20.0, 9_000_000),
        }
    )
    assert grc.over_bar(grown, baseline) == [
        f"{by_name} on relations-large: reads 16,385 rows over the baseline, more than 2 times"
        " the 0 on relations-small, counted as one granule of 8,192"
    ]
    assert "over" in grc.report(grown, baseline)
    assert "over" not in grc.report(_result(), baseline)
    # A read the baseline lacks cannot be held to it, and says so.
    del baseline["reads"]["hub-small"]["facts.path"]
    assert grc.over_bar(_result(), baseline) == [
        "facts.path on hub-large: no baseline for hub-small: rows rule not applied",
        "facts.path on hub-small: no baseline",
    ]


BY_NAME = "facts.related"


def _pair(small_rows: int, large_rows: int) -> dict[str, Any]:
    """A run whose reads filtered by a name read `small_rows` on the small fixtures and
    `large_rows` on the large ones."""
    return _result(
        {
            (fixture, read.name): _measure(
                10.0, 20.0, large_rows if fixture in grc.SMALL_OF else small_rows
            )
            for fixture in grc.FIXTURES
            for read in grc.READS
            if read.by_name
        }
    )


def _rows_lines(result: dict[str, Any], baseline: dict[str, Any]) -> list[str]:
    return [line for line in grc.over_bar(result, baseline) if line.startswith(f"{BY_NAME} on ")]


def test_a_run_equal_to_its_baseline_is_inside_the_rows_rule() -> None:
    # These reads read in proportion to the table as the server stands: the rule holds
    # what a change adds, so an unchanged server is inside on every fixture.
    unchanged = _pair(100_000, 1_000_000)

    assert grc.over_bar(unchanged, _pair(100_000, 1_000_000)) == []
    assert "over" not in grc.report(unchanged, unchanged)


def test_rows_added_in_proportion_to_the_table_are_over() -> None:
    # A join that reads the namespace's links adds ten times the rows on ten times the table.
    baseline = _pair(100_000, 1_000_000)
    joined = _pair(200_000, 2_000_000)

    assert _rows_lines(joined, baseline) == [
        f"{BY_NAME} on {large}: reads 1,000,000 rows over the baseline, more than 2 times"
        f" the 100,000 on {small}"
        for large, small in grc.SMALL_OF.items()
    ]
    assert f"| `{BY_NAME}` | `hub-large` | 2,000,000 | 1 | 10.0 ms | 20.0 ms | over |" in (
        grc.report(joined, baseline)
    )
    assert f"| `{BY_NAME}` | `hub-small` | 200,000 | 1 | 10.0 ms | 20.0 ms | inside |" in (
        grc.report(joined, baseline)
    )


def test_rows_added_by_key_are_inside() -> None:
    # A leg that reads by key adds rows that do not grow with the namespace.
    baseline = _pair(100_000, 1_000_000)

    assert grc.over_bar(_pair(120_000, 1_030_000), baseline) == []
    # At the bar is inside it, and one row more is over.
    assert grc.over_bar(_pair(120_000, 1_040_000), baseline) == []
    assert len(_rows_lines(_pair(120_000, 1_040_001), baseline)) == 2


def test_a_small_difference_counts_as_one_granule() -> None:
    # A read cannot read less than a granule, so a large fixture is held to twice a
    # granule where the small one adds less, or reads fewer rows than its baseline.
    baseline = _pair(100_000, 1_000_000)
    floor = 2 * grc.GRANULE_ROWS
    assert grc.GRANULE_ROWS == 8192

    assert grc.over_bar(_pair(100_100, 1_000_000 + floor), baseline) == []
    assert grc.over_bar(_pair(90_000, 1_000_000 + floor), baseline) == []
    assert _rows_lines(_pair(100_100, 1_000_000 + floor + 1), baseline) == [
        f"{BY_NAME} on {large}: reads 16,385 rows over the baseline, more than 2 times"
        f" the 100 on {small}, counted as one granule of 8,192"
        for large, small in grc.SMALL_OF.items()
    ]


def test_the_rows_rule_is_not_applied_without_a_baseline_of_both_fixtures() -> None:
    # The run adds rows in proportion to the table, which a baseline of both would refuse.
    joined = _pair(200_000, 2_000_000)
    small_only = _pair(100_000, 1_000_000)
    for large in grc.SMALL_OF:
        del small_only["reads"][large]

    lines = grc.over_bar(joined, small_only)

    assert _rows_lines(joined, small_only) == [
        f"{BY_NAME} on hub-large: no baseline",
        f"{BY_NAME} on relations-large: no baseline",
    ]
    assert not [line for line in lines if "times" in line]
    # A read of the whole namespace has no rows rule, so only its times lack a baseline.
    assert [line for line in lines if line.startswith("facts.list on ")] == [
        "facts.list on hub-large: no baseline",
        "facts.list on relations-large: no baseline",
    ]
    # Without the read on the small fixture the times are held and the rows rule is not,
    # which is never reported as inside.
    no_small_read = _pair(100_000, 1_000_000)
    del no_small_read["reads"]["hub-small"][BY_NAME]
    assert _rows_lines(joined, no_small_read) == [
        f"{BY_NAME} on hub-large: no baseline for hub-small: rows rule not applied",
        f"{BY_NAME} on relations-large: reads 1,000,000 rows over the baseline, more than 2"
        " times the 100,000 on relations-small",
        f"{BY_NAME} on hub-small: no baseline",
    ]
    assert f"| `{BY_NAME}` | `hub-large` | 2,000,000 | 1 | 10.0 ms | 20.0 ms | over |" in (
        grc.report(joined, no_small_read)
    )


def test_the_rows_rule_is_not_applied_to_a_run_without_the_small_fixture() -> None:
    # A run of the large fixture alone has no small figure to hold its rows to, which
    # is never reported as inside.
    baseline = _pair(100_000, 1_000_000)
    joined = _pair(200_000, 2_000_000)
    del joined["reads"]["hub-small"]

    lines = grc.over_bar(joined, baseline)

    assert _rows_lines(joined, baseline) == [
        f"{BY_NAME} on hub-large: not run on hub-small: rows rule not applied",
        f"{BY_NAME} on relations-large: reads 1,000,000 rows over the baseline, more than 2"
        " times the 100,000 on relations-small",
    ]
    # A read of the whole namespace has no rows rule, so it lacks nothing.
    assert not [line for line in lines if line.startswith("facts.list on ")]
    table = grc.report(joined, baseline)
    assert f"| `{BY_NAME}` | `hub-large` | 2,000,000 | 1 | 10.0 ms | 20.0 ms | over |" in table
    assert f"| `{BY_NAME}` | `hub-small` | not run |" in table
    assert "| `facts.list` | `hub-large` | 1,000 | 1 | 10.0 ms | 20.0 ms | inside |" in table


class _Wire(httpx.SyncByteStream):
    """A body the client reads from the transport, as a server's is: a response is
    timed up to the end of that read."""

    def __init__(self, body: bytes) -> None:
        self.body = body

    def __iter__(self) -> Iterator[bytes]:
        yield self.body


def _refusing(clock: ManualClock, refusals: int) -> httpx.MockTransport:
    """A server that takes 4 ms a request and refuses the first `refusals` of them."""
    sent = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal sent
        sent += 1
        # Past the cap the harness must have given up: a call sent again here would be
        # sent for as long as the server refuses.
        assert sent <= 9, "sent again after eight waits"
        clock.advance(0.004)
        if sent <= refusals:
            return httpx.Response(429, headers={"Retry-After": "2"}, json={"detail": "slow down"})
        return httpx.Response(200, headers={"X-Request-Id": "r-1"}, stream=_Wire(b'{"rows": [1]}'))

    return httpx.MockTransport(handler)


def test_a_refused_call_is_sent_again_and_its_wait_is_not_in_its_time(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clock = ManualClock()
    monkeypatch.setattr(time, "sleep", clock.sleep)
    monkeypatch.setattr(time, "perf_counter", clock)

    with httpx.Client(base_url="http://loom", transport=_refusing(clock, 2)) as http:
        took, request_id, out = grc._call(http, "facts.list", {"limit": 50})

    assert (request_id, out) == ("r-1", {"rows": [1]})
    assert clock.sleeps == [2.0, 2.0]
    assert took == pytest.approx(4.0)


def test_a_server_that_keeps_refusing_ends_the_call(monkeypatch: pytest.MonkeyPatch) -> None:
    clock = ManualClock()
    monkeypatch.setattr(time, "sleep", clock.sleep)

    with (
        httpx.Client(base_url="http://loom", transport=_refusing(clock, 9)) as http,
        pytest.raises(httpx.HTTPStatusError, match="slow down"),
    ):
        grc._call(http, "facts.list", {"limit": 50})

    assert clock.sleeps == [2.0] * 8

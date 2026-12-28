"""The vector method threshold watch's statements, run on clickhouse-local against the
table definitions of schemas/schema.sql: the size read of every vector base table and
graph table, the ledger's vector legs of both streams and its conflict check p95, the
live chunk count the watch reads with `knowledge.vector_search_set`'s own reader, and the
threshold slots written to and read back from each class's state table.

A defect these fail on: a size read that names a column one class's table lacks, counts
another model's document rows, or groups a memory scope by its enum's number instead of its
name; a graph read whose part count is not the scope's active parts, or that reads a
conversation's agent scopes apart from the namespace's; a ledger read that drops a leg of a
request that noted several, or of a mirror-marked request, or counts one outside its
window, or whose window leaves the ledger's ingestion skip index unused; a conflict p95
that reads another stage whose name ends in `conflict`, or another operation's; a live
chunk count that counts a hidden chunk, a superseded or retired one, or another model's;
and a slot written to the wrong state table, read back without its latest value, or read
beside an index slot.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from server.core import pg
from server.core.vectors.index.classes import CLASS_TABLES
from server.core.vectors.index.domain import ReportSlot
from server.knowledge.store import vector_index as chunk_index
from server.knowledge.store import vector_method_watch as store
from tests.unit.clickhouse_local import CLICKHOUSE, KeptCH, ddl

pytestmark = pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")

# One vector at the width the tables' codecs and graph indexes declare.
V = [0.1] * 3072
_TABLES = sorted(
    {spec.base for specs in CLASS_TABLES.values() for spec in specs}
    | {graph for specs in CLASS_TABLES.values() for spec in specs for graph in spec.graph}
)
SHARED = "support|memory|shared|codes_first|-|filtered|search"
PRIVATE = "support|memory|private|codes_first|-|-|search"


def _tables(tmp_path: Path, *tables: str) -> KeptCH:
    codecs = ("SET enable_quantized_codec = 1", "SET allow_suspicious_codecs = 1")
    return KeptCH(tmp_path, *codecs, *(ddl(t.removeprefix("loom.")) for t in tables))


def _memory(scope: str, key: str) -> dict[str, Any]:
    return {
        "org": "acme",
        "namespace": "support",
        "agent": "a",
        "user_id": "u",
        "session_id": "s",
        "memory_key": key,
        "memory_type": "semantic",
        "scope": scope,
        "embedding_model": "m",
        "version": 1,
        "embedding": V,
        "memory_key_embedding": V,
    }


def _graph(scope: str, model: str) -> dict[str, Any]:
    # Each model is a partition of its own, so each row is an active part no merge joins.
    return {
        "org": "acme",
        "namespace": "support",
        "agent": "a",
        "user_id": "u",
        "session_id": "s",
        "scope": scope,
        "embedding_model": model,
        "memory_key": "k",
        "version": 1,
        "created_at": "2026-01-01 00:00:00",
        "embedding": V,
    }


async def test_the_size_reads_count_every_class_table_by_scope(tmp_path: Path) -> None:
    ch = _tables(tmp_path, *_TABLES)
    chunk = {"source_uri": "doc://a", "content": "a", "embedding_model": "m", "embedding": V}
    await ch.insert(
        "loom.chunks",
        [
            {"org": "acme", "namespace": "docs", "chunk_idx": 0, **chunk},
            {"org": "acme", "namespace": "docs", "chunk_idx": 1, **chunk},
            {"org": "globex", "namespace": "docs", "chunk_idx": 0, **chunk},
            # Another model's rows, which no scan of the serving model reads.
            {"org": "acme", "namespace": "docs", "chunk_idx": 2, **chunk, "embedding_model": "m0"},
            {"org": "acme", "namespace": "old", "chunk_idx": 0, **chunk, "embedding_model": "m0"},
        ],
    )
    await ch.insert(
        "loom.memory_embeddings",
        [_memory("private", "a"), _memory("private", "b"), _memory("shared", "c")],
    )
    await ch.insert(
        "loom.memory_chunks",
        [
            {
                "org": "acme",
                "namespace": "support",
                "agent": "a",
                "session_id": "s",
                "chunk_index": 0,
                "content_sha256": "0" * 64,
                "content": "a",
                "embedding": V,
                "embedding_model": "m",
            }
        ],
    )
    await ch.insert(
        "loom.categories",
        [{"org": "acme", "namespace": "docs", "category_id": "c", "name": "n", "embedding": V}],
    )
    doc_graph = {
        "org": "acme",
        "namespace": "docs",
        "embedding_model": "m",
        "source_uri": "doc://a",
        "chunk_idx": 0,
        "doc_version": 1,
        "embedding": V,
    }
    await ch.insert("loom.chunk_vectors", [doc_graph])
    await ch.insert(
        "loom.memory_vectors",
        [_graph("shared", "m1"), _graph("shared", "m2"), _graph("private", "m1")],
    )
    # The chunk graph's rows, the `chunks` scope's, in a table of their own.
    await ch.insert(
        "loom.memory_chunk_vectors",
        [
            {
                "org": "acme",
                "namespace": "support",
                "agent": "a",
                "session_id": "s",
                "embedding_model": "m",
                "chunk_index": 0,
                "content_sha256": "0" * 64,
                "created_at": "2026-01-01 00:00:00",
                "embedding": V,
            }
        ],
    )
    # A document namespace's index moving from the first graph table to the second.
    await ch.insert("loom.chunk_vectors_2", [{**doc_graph, "chunk_idx": 1}])
    # One build of a namespace fills each agent's partition of a conversation's graph.
    turn = {"org": "acme", "namespace": "chat", "embedding_model": "m", "version": 1}
    await ch.insert(
        "loom.conversations_hnsw",
        [
            {**turn, "base": "conversation_embeddings", "scope": f"agent:{a}", "item_key": a}
            | {"embedding": V}
            for a in ("a", "b")
        ],
    )

    sized = await store.scope_rows(model="m", ch=ch)  # type: ignore[arg-type]
    assert sorted(sized) == sorted(
        [
            store.Sized("documents", "acme", "docs", "", 2, graphed=True),
            store.Sized("documents", "globex", "docs", "", 1, graphed=True),
            store.Sized("memory", "acme", "support", "private", 2, graphed=True),
            store.Sized("memory", "acme", "support", "shared", 1, graphed=True),
            store.Sized("memory", "acme", "support", "chunks", 1, graphed=False),
            store.Sized("other", "acme", "docs", "", 1, graphed=True),
        ]
    )
    assert await store.graph_rows(ch=ch) == {  # type: ignore[arg-type]
        ("loom.chunk_vectors", "acme", "docs", ""): store.Graph(1, 1),
        ("loom.chunk_vectors_2", "acme", "docs", ""): store.Graph(1, 1),
        ("loom.memory_vectors", "acme", "support", "shared"): store.Graph(2, 2),
        ("loom.memory_vectors", "acme", "support", "private"): store.Graph(1, 1),
        ("loom.memory_chunk_vectors", "acme", "support", "chunks"): store.Graph(1, 1),
        ("loom.conversations_hnsw", "acme", "chat", ""): store.Graph(2, 2),
    }


_EVENT = (
    "INSERT INTO {table} (ts, org, namespace, agent, user_id, session_id, "
    "operation, request_id, latency_ms, success, args) VALUES (now64(3) - "
    "toIntervalSecond({{age:UInt32}}), 'acme', {{ns:String}}, 'a', 'u', 's', {{op:String}}, "
    "{{op:String}}, 5, true, mapFromArrays({{keys:Array(String)}}, {{values:Array(String)}}))"
)


async def _event(
    ch: KeptCH,
    operation: str,
    args: dict[str, str],
    *,
    age: timedelta,
    ns: str = "support",
    table: str = "loom.agent_events",
) -> None:
    """One ledger row of `operation`, `age` ago, in the stream `table`."""
    params = {
        "age": int(age.total_seconds()),
        "ns": ns,
        "op": operation,
        "keys": list(args),
        "values": list(args.values()),
    }
    await ch.execute(_EVENT.format(table=table), params)


async def test_the_ledger_read_counts_each_leg_of_the_window(tmp_path: Path) -> None:
    ch = _tables(tmp_path, "agent_events", "agent_events_private")
    minute, key = timedelta(minutes=1), "out_vector_legs"
    await _event(ch, "memory.search", {key: json.dumps([SHARED, PRIVATE])}, age=minute)
    await _event(ch, "knowledge.search", {key: json.dumps([SHARED])}, age=2 * minute)
    # A request that read a mirror files its row in the private stream.
    marked = "loom.agent_events_private"
    await _event(ch, "knowledge.search", {key: json.dumps([SHARED])}, age=minute, table=marked)
    # Outside the window, and a request that noted no leg.
    await _event(ch, "memory.search", {key: json.dumps([PRIVATE])}, age=120 * minute)
    await _event(ch, "memory.search", {key: json.dumps([PRIVATE])}, age=120 * minute, table=marked)
    await _event(ch, "memory.search", {}, age=minute)
    legs = await store.ledger_legs(window_s=3600, ch=ch)  # type: ignore[arg-type]
    assert sorted(legs) == [("acme", PRIVATE, 1), ("acme", SHARED, 3)]


async def test_the_conflict_p95_reads_the_conflict_stage_of_memory_set(tmp_path: Path) -> None:
    ch = _tables(tmp_path, "agent_events")
    minute, stage = timedelta(minutes=1), "out_stage_ms"
    await _event(ch, "memory.set", {stage: "conflict=250,embed=40"}, age=minute)
    await _event(ch, "memory.set", {stage: "embed=300,conflict=250"}, age=2 * minute)
    # Another stage whose name ends in it, another operation, and an old write.
    await _event(ch, "memory.set", {stage: "embed=90,preconflict=999"}, age=minute, ns="other")
    await _event(ch, "memory.search", {stage: "conflict=900"}, age=minute)
    await _event(ch, "memory.set", {stage: "conflict=900"}, age=120 * minute)
    found = await store.conflict_p95(window_s=3600, ch=ch)  # type: ignore[arg-type]
    assert found == {("acme", "support"): 250.0}


# One part of 50,000 ledger rows of one month, a row an agent: all but the last row were
# written four hours before it.
_OLD_AND_NEW = (
    "INSERT INTO loom.agent_events (ts, ingested_at, org, namespace, agent, user_id, "
    "session_id, operation, request_id, latency_ms, success, args) SELECT at, at, 'acme', "
    "'support', concat('a', leftPad(toString(number), 5, '0')), 'u', 's', 'memory.set', 'r', "
    "5, true, map('out_vector_legs', {legs:String}, 'out_stage_ms', 'conflict=250') FROM "
    "(SELECT number, toDateTime64(if(number = 49999, {new:String}, {old:String}), 3, 'UTC') "
    "AS at FROM numbers(50000))"
)


def _skip_granules(plan: list[str], index: str) -> list[tuple[int, int]]:
    """The (selected, total) granules of each read of `plan` that the skip index `index`
    weighed."""
    found = []
    for i, line in enumerate(plan):
        if line.rstrip().endswith(f"Name: {index}"):  # a union's reads are drawn as a tree
            granules = next(g for g in plan[i:] if "Granules:" in g).split("Granules:")[1]
            selected, total = granules.strip().split("/")
            found.append((int(selected), int(total)))
    return found


@pytest.mark.parametrize("sql", [store.LEDGER_LEGS_SQL, store.CONFLICT_P95_SQL])
async def test_the_ledger_reads_prune_their_window_by_the_ingestion_skip_index(
    tmp_path: Path, sql: str
) -> None:
    """`ts`, fourth in the sorting key, prunes no granule of a part whose agents differ
    from row to row; the `ingested_at` skip index reads only the granule of the window's
    row."""
    ch = _tables(tmp_path, "agent_events", "agent_events_private")
    old, new = datetime(2026, 6, 15, 8, tzinfo=UTC), datetime(2026, 6, 15, 12, tzinfo=UTC)
    stamp = "%Y-%m-%d %H:%M:%S"
    await ch.execute(
        _OLD_AND_NEW,
        {"legs": json.dumps([SHARED]), "old": old.strftime(stamp), "new": new.strftime(stamp)},
    )
    window = int((datetime.now(UTC) - (old + timedelta(hours=2))).total_seconds())
    legs = await store.ledger_legs(window_s=window, ch=ch)  # type: ignore[arg-type]
    p95 = await store.conflict_p95(window_s=window, ch=ch)  # type: ignore[arg-type]
    assert legs == [("acme", SHARED, 1)] and p95 == {("acme", "support"): 250.0}
    explained = await ch.query_all(f"EXPLAIN indexes = 1 {sql}", {"window": window})
    ((selected, total),) = _skip_granules([r["explain"] for r in explained], "ingested_at_idx")
    assert selected == 1 and total > 1


async def test_the_live_chunk_count_counts_the_live_chunks_of_the_model(tmp_path: Path) -> None:
    ch = _tables(tmp_path, "chunks", "chunk_supersessions")
    chunk = {"org": "acme", "namespace": "docs", "content": "a", "embedding": V}
    live = {**chunk, "source_uri": "doc://a", "embedding_model": "m"}
    await ch.insert(
        "loom.chunks",
        [
            {**live, "chunk_idx": 0},
            {**live, "chunk_idx": 1},
            # Another model's, a hidden one, a superseded one and one of a retired version.
            {**live, "chunk_idx": 2, "embedding_model": "other"},
            {**live, "chunk_idx": 3, "hidden": 1},
            {**live, "chunk_idx": 4, "doc_superseded_at": "2026-01-01 00:00:00"},
            {**chunk, "source_uri": "doc://b", "embedding_model": "m", "chunk_idx": 0},
        ],
    )
    await ch.insert(
        "loom.chunk_supersessions",
        [
            {
                "org": "acme",
                "namespace": "docs",
                "embedding_model": "m",
                "source_uri": "doc://b",
                "doc_version": 0,
                "superseded_at": "2026-01-01 00:00:00",
            }
        ],
    )

    async def count(namespace: str) -> int:
        return await chunk_index.live_chunks(
            "acme",
            namespace,
            model="m",
            settings=store.SIZE_SETTINGS,
            ch=ch,  # type: ignore[arg-type]
        )

    assert await count("docs") == 2
    assert await count("none") == 0


def _slot(namespace: str, cls: Any, kind: str, scope: str, value: str, share: float) -> Any:
    detail = json.dumps({"share": share})
    return ReportSlot("acme", namespace, cls, store.slot(kind, cls, scope), value, detail)


async def test_the_slots_are_written_to_each_class_state_table_and_read_back(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(pg, "enabled", lambda: False)
    ch = _tables(tmp_path, *sorted({s.state_table for s in store.STATE_SPECS}))
    await ch.execute(
        "INSERT INTO loom.chunk_vector_state (org, namespace, slot, value) "
        "VALUES ('acme', 'docs', 'method', 'hnsw')"
    )
    await store.write_slots(
        [
            _slot("support", "memory", store.THRESHOLD, "shared", "report", 0.9),
            _slot("support", "memory", store.NOT_HELPING, "shared", "clear", 0.9),
            _slot("support", "memory", store.THRESHOLD, "private", "report", 0.85),
            _slot("docs", "documents", store.THRESHOLD, "", "over", 1.1),
            _slot("api-main", "code", store.THRESHOLD, "", "report", 0.8),
        ],
        ch=ch,  # type: ignore[arg-type]
    )
    await store.write_slots(
        [_slot("support", "memory", store.THRESHOLD, "shared", "over", 1.2)],
        ch=ch,  # type: ignore[arg-type]
    )

    found = {(r.namespace, r.slot): r for r in await store.report_slots(ch=ch)}  # type: ignore[arg-type]
    assert {k: (r.value, r.detail) for k, r in found.items()} == {
        ("support", "threshold/memory/shared"): ("over", {"share": 1.2}),
        ("support", "not_helping/memory/shared"): ("clear", {"share": 0.9}),
        ("support", "threshold/memory/private"): ("report", {"share": 0.85}),
        ("docs", "threshold/documents/"): ("over", {"share": 1.1}),
        ("api-main", "threshold/code/"): ("report", {"share": 0.8}),
    }
    assert all(r.org == "acme" and r.written_at.tzinfo is not None for r in found.values())
    assert len(await store.report_slots("acme", ch=ch)) == 5  # type: ignore[arg-type]
    assert await store.report_slots("globex", ch=ch) == []  # type: ignore[arg-type]
    held = await store.namespace_slots("acme", "support", ["memory"], ch=ch)  # type: ignore[arg-type]
    assert sorted((r.slot, r.value) for r in held["memory"]) == [
        ("not_helping/memory/shared", "clear"),
        ("threshold/memory/private", "report"),
        ("threshold/memory/shared", "over"),
    ]
    classes = ["memory", "documents", "code"]
    docs = await store.namespace_slots("acme", "docs", classes, ch=ch)  # type: ignore[arg-type]
    assert {c: [(r.slot, r.value) for r in rows] for c, rows in docs.items()} == {
        "memory": [],
        "documents": [("threshold/documents/", "over")],
        "code": [],
    }
    stored = await ch.query_all(
        "SELECT namespace, vector_class, actor FROM loom.chunk_vector_state FINAL "
        "WHERE slot != 'method' ORDER BY namespace"
    )
    assert stored == [
        {"namespace": "docs", "vector_class": "documents", "actor": store.WATCH_ACTOR},
    ]
    code = await ch.query_all("SELECT namespace, slot, actor FROM loom.code_vector_state FINAL")
    assert code == [
        {"namespace": "api-main", "slot": "threshold/code/", "actor": store.WATCH_ACTOR},
    ]

"""The vector-index gauges read keys the OTel probe computes, the failed builds this
process wrote, and every replica's document reads and cache misses."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest

from server.core.vectors.index import budget
from server.core.vectors.index.classes import SHARED_GRAPH_CLASSES
from server.observability import otel_probes
from server.settings import settings
from tests.unit import clickhouse_local

needs_clickhouse = pytest.mark.skipif(
    clickhouse_local.CLICKHOUSE is None, reason="needs the clickhouse binary"
)


def test_gauges_read_keys_the_probe_returns() -> None:
    """The three index gauges read keys `_probe_state` must compute, or they
    emit nothing (the invariant test's rule, applied to the index gauges)."""
    from pathlib import Path

    root = Path(__file__).resolve().parents[2]
    otel = (root / "server" / "observability" / "otel_probes.py").read_text()
    metrics = (root / "server" / "observability" / "metrics_gauges.py").read_text()
    for gauge, key in {
        "loom.vector_index.searches_total": "usearch_searches_total",
        "loom.vector_index.adds_total": "usearch_adds_total",
        "loom.vector_index.reads_indexed_ratio": "vector_reads_indexed_ratio",
    }.items():
        assert f'name="{gauge}"' in metrics
        assert f'_reading("{key}")' in metrics
        assert f"AS {key}" in otel
        assert f'"{key}":' in otel


class _QueryLog:
    """A probe client whose cluster read fails with `error` (None: it answers `rows`)."""

    def __init__(self, error: str | None = None, rows: list[tuple] | None = None) -> None:
        self.error = error
        self.rows = rows if rows is not None else [("ch-1", 40, 30), ("ch-2", 10, None)]
        self.sent: list[str] = []
        self.parameters: list[object] = []

    def query(
        self, sql: str, *_: object, parameters: object = None, **__: object
    ) -> SimpleNamespace:
        self.sent.append(sql)
        self.parameters.append(parameters)
        if self.error and "clusterAllReplicas" in sql:
            raise RuntimeError(self.error)
        return SimpleNamespace(result_rows=self.rows)


def _probe(monkeypatch: pytest.MonkeyPatch, client: _QueryLog, cluster: str) -> dict:
    monkeypatch.setattr(otel_probes, "_probe_client", lambda: client)
    monkeypatch.setattr(settings, "ch_cluster", cluster)
    return otel_probes._probe_index_cache()


def test_the_document_cache_probe_reads_every_replica_and_names_each(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """One series per ClickHouse replica: its document reads and their cache misses,
    a replica with no miss at 0."""
    client = _QueryLog()

    got = _probe(monkeypatch, client, "default")

    assert len(client.sent) == 1
    assert "FROM clusterAllReplicas('default', system.query_log)" in client.sent[0]
    assert "NOT startsWith(log_comment, 'worker.')" in client.sent[0]
    assert got == {
        "document_index_reads": [(40.0, {"replica": "ch-1"}), (10.0, {"replica": "ch-2"})],
        "document_index_cache_misses": [(30.0, {"replica": "ch-1"}), (0.0, {"replica": "ch-2"})],
    }


def test_a_server_without_the_cluster_reads_its_own_log(monkeypatch: pytest.MonkeyPatch) -> None:
    """With no LOOM_CH_CLUSTER, or one the server does not know (code 701), the probe
    reads the connected server's log; any other failure is the probe's failure."""
    unknown = _QueryLog("Code: 701. DB::Exception: Requested cluster 'x' not found")
    assert _probe(monkeypatch, unknown, "x")
    assert ["clusterAllReplicas" in sql for sql in unknown.sent] == [True, False]
    assert "FROM system.query_log" in unknown.sent[1]

    local = _QueryLog()
    assert _probe(monkeypatch, local, "")
    assert ["clusterAllReplicas" in sql for sql in local.sent] == [False]

    with pytest.raises(RuntimeError, match="Code: 241"):
        _probe(monkeypatch, _QueryLog("Code: 241. DB::Exception: memory limit"), "default")


def test_the_search_leg_probe_names_each_leg_and_quantile(monkeypatch: pytest.MonkeyPatch) -> None:
    """One series per leg and quantile of a search's CPU seconds, and the leg's searches;
    read from the connected server's log when the cluster is unknown."""
    from server.core.leg_work import SEARCH_LEGS

    client = _QueryLog(
        "Code: 701. DB::Exception: Requested cluster 'x' not found",
        rows=[("knowledge_vector", 30, 0.2, 1.4), ("memory_lexical", 4, None, 0.3)],
    )
    monkeypatch.setattr(otel_probes, "_probe_client", lambda: client)
    monkeypatch.setattr(settings, "ch_cluster", "x")

    got = otel_probes._probe_search_legs()

    assert ["clusterAllReplicas" in sql for sql in client.sent] == [True, False]
    assert "FROM system.query_log" in client.sent[1]
    assert client.parameters[1] == {"legs": list(SEARCH_LEGS)}
    assert got == {
        "search_leg_cpu_seconds": [
            (0.2, {"leg": "knowledge_vector", "quantile": "0.5"}),
            (1.4, {"leg": "knowledge_vector", "quantile": "0.95"}),
            (0.0, {"leg": "memory_lexical", "quantile": "0.5"}),
            (0.3, {"leg": "memory_lexical", "quantile": "0.95"}),
        ],
        "search_leg_searches": [
            (30.0, {"leg": "knowledge_vector"}),
            (4.0, {"leg": "memory_lexical"}),
        ],
    }


@needs_clickhouse
def test_the_search_leg_probe_sums_each_searchs_statements_of_a_leg() -> None:
    """Fails when a search's statements of a leg are not summed before the quantiles, when
    a statement that a deadline stopped does not count, when a statement's start, a
    statement without the leg's word, an unknown leg, an insert or an old one counts, or
    when a word inside the op's tag is read as the leg."""
    from server.core.leg_work import SEARCH_LEGS

    def row(
        comment: str,
        cpu_us: int,
        kind: str = "Select",
        age_s: int = 60,
        type_: str = "QueryFinish",
    ) -> str:
        return (
            f"('{comment}', map('UserTimeMicroseconds', {cpu_us}, 'SystemTimeMicroseconds', 0), "
            f"toDate(now() - {age_s}), now() - {age_s}, '{type_}', '{kind}')"
        )

    stopped = "ExceptionWhileProcessing"
    rows = [
        row("knowledge.search r1 leg:knowledge_vector:aa", 200_000),
        row("knowledge.search r1 leg:knowledge_vector:aa scan_slot", 200_000, type_=stopped),
        row("knowledge.search r1 leg:knowledge_vector:aa scan_slot", 9_000_000, type_="QueryStart"),
        row("knowledge.search r1 leg:knowledge_vector:aa", 9_000_000, type_="ExceptionBeforeStart"),
        row("knowledge.search r1 leg:knowledge_vector:aa", 100_000),
        row("knowledge.search r2 leg:knowledge_vector:bb", 2_000_000),
        row("knowledge.search r9 leg:knowledge_vector:fe", 1_500_000, type_=stopped),
        row("knowledge.search r8 leg:knowledge_vector:a1", 1_000_000),
        row("knowledge.search r3 leg:knowledge_vector:cc", 9_000_000, age_s=1200),
        row("knowledge.search r3 leg:knowledge_vector:dd", 9_000_000, kind="Insert"),
        row("knowledge.search r4", 9_000_000),
        row("knowledge.search r5 leg:forged_leg:ee", 9_000_000),
        row("xleg:memory_vector:ff r6", 9_000_000),
        row("memory.search r7 leg:memory_lexical:ab12", 100_000),
    ]
    setup = [
        "CREATE TABLE loom.query_log (log_comment String, "
        "ProfileEvents Map(String, UInt64), event_date Date, event_time DateTime, "
        "type String, query_kind String) ENGINE = Memory",
        "INSERT INTO loom.query_log VALUES " + ", ".join(rows),
    ]
    sql = otel_probes._SEARCH_LEG_CPU_SQL.format(source="loom.query_log")

    got = clickhouse_local.run(setup, sql, {"legs": list(SEARCH_LEGS)})

    assert [(r["leg"], int(r["searches"]), r["p50"], r["p95"]) for r in got] == [
        ("knowledge_vector", 4, 1.5, 2.0),
        ("memory_lexical", 1, 0.1, 0.1),
    ]


def test_the_search_leg_gauges_register_only_with_a_probe() -> None:
    from server.observability import metrics_gauges

    made: dict[str, str] = {}

    class _Meter:
        def create_observable_gauge(self, *, name: str, unit: str, **_: object) -> None:
            made[name] = unit

    metrics_gauges._register_search_leg_gauges(_Meter(), None)
    assert made == {}
    metrics_gauges._register_search_leg_gauges(_Meter(), dict)
    assert made == {"loom.search.leg_cpu_seconds": "s", "loom.search.leg_searches": "{search}"}


def test_the_failed_builds_gauge_exports_each_count(monkeypatch: pytest.MonkeyPatch) -> None:
    from server.core.vectors.index import build
    from server.observability import metrics_gauges

    counts = {
        ("chunk_vectors", "recall_check_failed"): 2,
        ("memory_vectors", "recall_check_failed"): 0,
    }
    monkeypatch.setattr(build, "failed_builds", lambda: counts)
    made: dict[str, list] = {}

    class _Meter:
        def create_observable_gauge(self, *, name: str, callbacks: list, **_: object) -> None:
            made[name] = callbacks

    metrics_gauges._register_store_gauges(_Meter(), lambda _key: lambda _options: [])
    (callback,) = made["loom.vector_index.failed_builds_total"]
    got = {(o.attributes["index"], o.attributes["reason"]): o.value for o in callback(None)}
    assert got == counts


def _gauges() -> dict[str, list]:
    from server.observability import metrics_gauges

    made: dict[str, list] = {}

    class _Meter:
        def create_observable_gauge(self, *, name: str, callbacks: list, **_: object) -> None:
            made[name] = callbacks

    metrics_gauges._register_store_gauges(_Meter(), lambda _key: lambda _options: [])
    return made


def _read(made: dict[str, list], name: str) -> dict[tuple[str, ...], float]:
    (callback,) = made[name]
    return {tuple(sorted((o.attributes or {}).items())): o.value for o in callback(None)}


@pytest.fixture
def levels():
    from server.core.vectors.index import budget

    budget.reset_levels()
    yield budget
    budget.reset_levels()


def test_the_budget_gauges_export_what_the_last_pass_read(levels) -> None:
    """The budget and the used bytes from the latest pass, with no org label; each
    index's loaded bytes and waiting builds by state; nothing from a process whose
    build passes stopped or never ran here."""
    made = _gauges()
    assert _read(made, "loom.vector_index.budget_bytes") == {}
    assert _read(made, "loom.vector_index.builds_waiting") == {}

    import time

    now = time.monotonic()
    stale = now - levels.LEVELS_FRESH_SECONDS - 1
    levels.record_levels(
        "chunk_vectors", levels.Levels(limit=800, used=500, loaded=300, queued=2, held=1, at=stale)
    )
    # A process whose worker moved elsewhere stops reporting.
    assert _read(made, "loom.vector_index.budget_bytes") == {}

    levels.record_levels(
        "chunk_vectors", levels.Levels(limit=800, used=500, loaded=300, queued=2, held=1, at=now)
    )
    levels.record_levels(
        "memory_vectors",
        levels.Levels(limit=900, used=600, loaded=200, queued=0, held=0, at=now + 1),
    )
    assert _read(made, "loom.vector_index.budget_bytes") == {(): 900}
    assert _read(made, "loom.vector_index.budget_used_bytes") == {(): 600}
    assert _read(made, "loom.vector_index.loaded_bytes") == {
        (("index", "chunk_vectors"),): 300,
        (("index", "memory_vectors"),): 200,
    }
    assert _read(made, "loom.vector_index.builds_waiting") == {
        (("index", "chunk_vectors"), ("state", "held")): 1,
        (("index", "chunk_vectors"), ("state", "queued")): 2,
        (("index", "memory_vectors"), ("state", "held")): 0,
        (("index", "memory_vectors"), ("state", "queued")): 0,
    }


def test_an_unread_budget_exports_no_budget_but_the_used_bytes(levels) -> None:
    import time

    levels.record_levels(
        "chunk_vectors",
        levels.Levels(limit=None, used=500, loaded=500, queued=0, held=0, at=time.monotonic()),
    )
    made = _gauges()
    assert _read(made, "loom.vector_index.budget_bytes") == {}
    assert _read(made, "loom.vector_index.budget_used_bytes") == {(): 500}


def test_a_pass_with_no_index_to_build_leaves_the_deployments_levels(levels) -> None:
    """The memory index's pass, with no namespace to build, reads neither the budget
    nor the graphs. Run after the document index's pass, it leaves the budget and the
    used bytes that pass read, and reports its own index's levels."""
    import time

    now = time.monotonic()
    levels.record_levels(
        "chunk_vectors", levels.Levels(limit=800, used=900, loaded=900, queued=0, held=1, at=now)
    )
    levels.record_levels(
        "memory_vectors",
        levels.Levels(limit=None, used=None, loaded=0, queued=0, held=0, at=now + 1),
    )
    made = _gauges()
    assert _read(made, "loom.vector_index.budget_bytes") == {(): 800}
    assert _read(made, "loom.vector_index.budget_used_bytes") == {(): 900}
    assert _read(made, "loom.vector_index.loaded_bytes") == {
        (("index", "chunk_vectors"),): 900,
        (("index", "memory_vectors"),): 0,
    }


def test_the_disagreements_gauge_exports_each_index(levels, monkeypatch) -> None:
    monkeypatch.setattr(levels, "disagreed", lambda: {"chunk_vectors": 3})
    assert _read(_gauges(), "loom.vector_index.loaded_bytes_disagreed_total") == {
        (("index", "chunk_vectors"),): 3
    }


def test_the_cold_and_timeout_gauges_export_each_replica_and_index() -> None:
    """The ready indexes cold on each replica, as this process's last build pass found
    them, and the graph reads past their limit since it started."""
    from server.core.vectors.index import warm

    warm.reset()
    try:
        made = _gauges()
        assert _read(made, "loom.vector_index.cold_scopes") == {}
        warm.record_cold("chunk_vectors", {"ch-1": 2, "ch-2": 0})
        warm.note_read_timeout("chunk_vectors")
        warm.note_read_timeout("chunk_vectors")
        assert _read(made, "loom.vector_index.cold_scopes") == {
            (("index", "chunk_vectors"), ("replica", "ch-1")): 2,
            (("index", "chunk_vectors"), ("replica", "ch-2")): 0,
        }
        assert _read(made, "loom.vector_index.read_timeouts_total") == {
            (("index", "chunk_vectors"),): 2
        }
    finally:
        warm.reset()


class _Parts:
    """A probe client that answers the graph tables' active parts and their part limits,
    (table, engine, own, plain default, Replicated default) rows."""

    def __init__(
        self, tables: list[tuple[str, int]], limits: list[tuple[str, str, str, int, int]]
    ) -> None:
        self.answers = {otel_probes._VECTOR_PARTS_SQL: tables, budget.MAX_PARTS_OF: limits}
        self.sent: list[tuple[str, dict[str, object]]] = []

    def query(self, sql: str, parameters: dict[str, object] | None = None) -> SimpleNamespace:
        self.sent.append((sql, dict(parameters or {})))
        return SimpleNamespace(result_rows=self.answers[sql])


def test_the_parts_probe_exports_every_graph_table_and_its_own_budget(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """One series per graph table of every class, a table with no active part at 0, and
    the part budget of each table ClickHouse names, by table: the setting, or half the
    table's own limit, else its engine's server default, where that is less. One
    statement reads every table's parts and one every table's limit."""
    names = otel_probes._GRAPH_TABLES
    client = _Parts(
        [("chunk_vectors", 1_900), ("chunk_vectors_3", 12)],
        [
            ("chunk_vectors", "MergeTree", "10000", 100_000, 100_000),
            ("chunk_vectors_2", "ReplicatedMergeTree", "", 100_000, 2_400),
            *((t, "ReplacingMergeTree", "", 100_000, 2_400) for t in names[2:]),
        ],
    )
    monkeypatch.setattr(otel_probes, "_probe_client", lambda: client)
    monkeypatch.setattr(settings, "vector_index_part_budget", 2_500)

    got = otel_probes._probe_vector_parts()

    tables = {"tables": list(names)}
    assert client.sent == [(otel_probes._VECTOR_PARTS_SQL, tables), (budget.MAX_PARTS_OF, tables)]
    assert got["vector_parts"] == [
        (1_900.0, {"table": "chunk_vectors"}),
        (0.0, {"table": "chunk_vectors_2"}),
        (12.0, {"table": "chunk_vectors_3"}),
        (0.0, {"table": "chunk_vectors_4"}),
        (0.0, {"table": "memory_vectors"}),
        (0.0, {"table": "memory_chunk_vectors"}),
        *((0.0, {"table": f"{cls}_hnsw"}) for cls in SHARED_GRAPH_CLASSES),
    ]
    assert got.keys() == {"vector_parts", "vector_part_budget"}
    assert got["vector_part_budget"] == [
        (2_500.0, {"table": "chunk_vectors"}),
        (1_200.0, {"table": "chunk_vectors_2"}),
        *((2_500.0, {"table": t}) for t in names[2:]),
    ]


def test_the_parts_probe_exports_no_budget_for_a_table_clickhouse_does_not_name(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = _Parts([], [("chunk_vectors", "MergeTree", "", 3_000, 3_000)])
    monkeypatch.setattr(otel_probes, "_probe_client", lambda: client)
    monkeypatch.setattr(settings, "vector_index_part_budget", 2_500)

    got = otel_probes._probe_vector_parts()

    assert got["vector_part_budget"] == [(1_500.0, {"table": "chunk_vectors"})]


def test_the_cache_probe_reads_every_document_graph_table(monkeypatch: pytest.MonkeyPatch) -> None:
    """The document reads count a read of any of the class's graph tables, named in
    Loom's database as the query log names them."""
    sent: list[Any] = []

    class _Log(_QueryLog):
        def query(self, sql: str, *_: object, **kw: Any) -> SimpleNamespace:
            sent.append(kw.get("parameters"))
            return super().query(sql)

    _probe(monkeypatch, _Log(), "")
    (params,) = sent
    graphs = ["chunk_vectors", "chunk_vectors_2", "chunk_vectors_3", "chunk_vectors_4"]
    assert params["graphs"] == [f"{otel_probes.database()}.{t}" for t in graphs]

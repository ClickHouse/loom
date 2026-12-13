"""scripts/gates/p1h_check.py: the read-only check of the vector indexes at cell scale.
Each named check is judged over recorded system-table and state rows, passing and failing
its pass line; the run prints every number with its pass line, exits by the worst verdict,
and with --documents reads only the document half of the cache check."""

from __future__ import annotations

import json
from typing import Any

import pytest

from scripts.gates import p1h_check as p1h
from server.core.vectors.index import domain as vi
from server.core.vectors.index.build import PASS_BUDGET_SECONDS
from server.core.vectors.index.domain import IndexState
from server.knowledge.domain.vector_index import DOCUMENT_INDEX
from server.memory.domain.vector_index import MEMORY_INDEX
from server.settings import settings
from tests.unit import clickhouse_local

NOW_MS = 1_800_000_000_000


@pytest.fixture(autouse=True)
def _cluster(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "ch_cluster", "default")


def state(
    namespace: str = "ns",
    *,
    method: str = vi.HNSW,
    build: str = vi.READY,
    age_s: float = 60,
    detail: dict[str, Any] | None = None,
    reset_s: float | None = None,
    reset_reason: str = "",
    purge_s: float | None = None,
    started_s: float | None = None,
    ready_s: float | None = None,
) -> IndexState:
    """One namespace's state as the build reads it; every time an age in seconds."""
    ages = {vi.STARTED_AT: started_s, vi.READY_AT: ready_s}
    return IndexState(
        org="acme",
        namespace=namespace,
        method=method,
        method_age_ms=0,
        reset=0 if reset_s is None else NOW_MS - int(reset_s * 1000),
        reset_pending=False,
        build=build,
        build_age_ms=int(age_s * 1000),
        detail=detail or {},
        ages_ms={k: int(v * 1000) for k, v in ages.items() if v is not None},
        reset_reason=reset_reason,
        purge_age_ms=None if purge_s is None else int(purge_s * 1000),
    )


# (a) ready indexes a build pass covers


def test_fresh_ready_stamps_and_passes_inside_the_budget_pass() -> None:
    check = p1h.check_freshness([state("a", age_s=30), state("b", age_s=600)], [12.0, 99.5])
    assert check.verdict == p1h.PASS
    assert "indexed namespaces 2, ready 2" in check.lines[0]


def test_a_ready_stamp_past_the_freshness_fails() -> None:
    check = p1h.check_freshness([state("a"), state("old", age_s=601)], [10.0])
    assert check.verdict == p1h.FAIL
    assert any("acme/old" in line for line in check.lines)


def test_a_pass_past_the_budget_fails() -> None:
    check = p1h.check_freshness([state()], [10.0, PASS_BUDGET_SECONDS + 0.1])
    assert check.verdict == p1h.FAIL


def test_a_stale_build_row_of_a_namespace_turned_off_is_not_judged() -> None:
    off = state("off", method=vi.BRUTE_FORCE, age_s=5000)
    assert p1h.check_freshness([state(), off], [10.0]).verdict == p1h.PASS


@pytest.mark.parametrize(
    ("states", "passes"),
    [([], [10.0]), ([state(build=vi.BUILDING)], [10.0]), ([state()], [])],
)
def test_freshness_with_no_ready_index_or_no_pass_is_not_measured(
    states: list[IndexState], passes: list[float]
) -> None:
    assert p1h.check_freshness(states, passes).verdict == p1h.UNMEASURED


# (b) merge cost


def merge(rows: int, cpu_s: float) -> p1h.Merge:
    return p1h.Merge(replica="r1", rows=rows, seconds=cpu_s / 4, cpu_s=cpu_s)


def test_the_law_band_holds_the_measured_figures() -> None:
    low, high = p1h.law_band(p1h.LAW_ROWS)
    assert low == pytest.approx(19.64 * 0.75) and high == pytest.approx(19.64 * 1.25)
    # 0.40-0.52k CPU-s at 600k rows and 0.74-1.02k at 1M, widened by the margin
    for rows, (lo, hi) in {600_000: (396, 520), 1_000_000: (739, 1025)}.items():
        low, high = p1h.law_band(rows)
        assert low == pytest.approx(lo * 0.75, rel=0.01)
        assert high == pytest.approx(hi * 1.25, rel=0.01)


def test_merges_inside_the_band_pass_and_smaller_ones_are_recorded() -> None:
    merges = [merge(600_000, 450), merge(1_000_000, 1200), merge(2_000, 0.5)]
    check = p1h.check_merges(merges, {"r1": 16}, {}, {}, hours=24)
    assert check.verdict == p1h.PASS
    assert any("r1 16" in line for line in check.lines)
    assert any("smaller merges 1" in line for line in check.lines)


@pytest.mark.parametrize("cpu_s", [290.0, 660.0])
def test_a_merge_outside_the_band_fails(cpu_s: float) -> None:
    check = p1h.check_merges([merge(600_000, cpu_s)], {"r1": 16}, {}, {}, hours=24)
    assert check.verdict == p1h.FAIL


def test_merges_with_none_at_the_law_size_are_not_measured() -> None:
    check = p1h.check_merges([merge(50_000, 20.0)], {"r1": 16}, {}, {}, hours=24)
    assert check.verdict == p1h.UNMEASURED


def test_the_write_side_is_recorded_by_writer() -> None:
    parts = {"pg_batch.flush": 8640, "worker.memory_vector_index": 864}
    check = p1h.check_merges([merge(600_000, 450)], {}, parts, {"pg_batch.flush": 3}, hours=24)
    assert check.verdict == p1h.PASS
    text = "\n".join(check.lines)
    assert "pg_batch.flush 8,640 (0.1/s)" in text
    assert "worker.memory_vector_index 864 (0.01/s)" in text
    assert "failed index inserts, by writer: pg_batch.flush 3" in text


# (c) cache fit


def replica(name: str = "r1", **counts: int) -> p1h.Replica:
    fields = {
        "cache_bytes": 5 << 30,
        "held_bytes": 1 << 30,
        "graph_parts": 10,
        "searches": 100,
        "search_misses": 4,
        "build_reads": 0,
        "build_misses": 0,
    }
    return p1h.Replica(name, **{**fields, **counts})


def ready(namespace: str = "docs", graph_bytes: int = 1 << 20) -> IndexState:
    return state(namespace, detail={"graph_bytes": graph_bytes})


def test_misses_within_one_load_per_graph_part_pass() -> None:
    replicas = [replica("r1", search_misses=12), replica("r2", search_misses=0)]
    check = p1h.check_cache(replicas, churn=2, states={DOCUMENT_INDEX: [ready()]})
    assert check.verdict == p1h.PASS
    assert any("r1:" in line and "at most 12 graph loads" in line for line in check.lines)


def test_a_replica_that_loads_a_graph_again_fails() -> None:
    replicas = [replica("r1", search_misses=13), replica("r2")]
    check = p1h.check_cache(replicas, churn=2, states={DOCUMENT_INDEX: [ready()]})
    assert check.verdict == p1h.FAIL


def test_a_cache_too_small_build_fails() -> None:
    failed = state("big", build=vi.FAILED, detail={"reason": vi.CACHE_TOO_SMALL})
    check = p1h.check_cache([replica()], churn=0, states={DOCUMENT_INDEX: [ready(), failed]})
    assert check.verdict == p1h.FAIL
    assert any("acme/big" in line for line in check.lines)


def test_the_memory_build_reads_count_in_the_whole_check() -> None:
    states = {DOCUMENT_INDEX: [ready()], MEMORY_INDEX: [ready("mem")]}
    over = replica(search_misses=6, build_reads=50, build_misses=5)
    assert p1h.check_cache([over], churn=0, states=states).verdict == p1h.FAIL
    within = replica(search_misses=6, build_reads=50, build_misses=4)
    check = p1h.check_cache([within], churn=0, states=states)
    assert check.verdict == p1h.PASS
    assert any("memory build reads 50" in line for line in check.lines)


@pytest.mark.parametrize(
    ("replicas", "states"),
    [
        ([replica()], {DOCUMENT_INDEX: []}),
        ([replica(searches=0, search_misses=0)], {DOCUMENT_INDEX: [ready()]}),
    ],
)
def test_cache_with_no_ready_graph_or_no_read_is_not_measured(
    replicas: list[p1h.Replica], states: dict[Any, list[IndexState]]
) -> None:
    assert p1h.check_cache(replicas, churn=0, states=states).verdict == p1h.UNMEASURED


# (d) the window after an erasure or a purge


def test_the_window_runs_from_the_event_to_the_next_ready_row() -> None:
    erased = state(reset_s=600, reset_reason=vi.RESET_ERASURE, started_s=590, ready_s=200)
    assert p1h.window_of(erased, NOW_MS) == p1h.Window("acme", "ns", 0, "erasure", 400.0, True)


def test_a_purge_the_build_has_not_answered_leaves_the_window_open() -> None:
    # the build began before the purge: the next audit begins it again
    purged = state(purge_s=300, started_s=4000, ready_s=3800)
    assert p1h.window_of(purged, NOW_MS) == p1h.Window("acme", "ns", 0, "purge", 300.0, False)


def test_the_newer_of_an_erasure_and_a_purge_opens_the_window() -> None:
    both = state(reset_s=900, reset_reason=vi.RESET_ERASURE, purge_s=100, started_s=50, ready_s=10)
    window = p1h.window_of(both, NOW_MS)
    assert window is not None and (window.event, window.seconds) == ("purge", 90.0)


def test_a_reset_that_is_not_an_erasure_opens_no_window() -> None:
    assert p1h.window_of(state(reset_s=60, reset_reason=vi.RESET_SET), NOW_MS) is None


def test_windows_and_rebuilds_are_recorded() -> None:
    big = state(
        "big",
        detail={"rows": 1_000_000},
        reset_s=600,
        reset_reason=vi.RESET_ERASURE,
        started_s=590,
        ready_s=200,
    )
    small = state("small", detail={"rows": 700_000}, purge_s=30, started_s=4000, ready_s=3900)
    check = p1h.check_window(
        [big, small], NOW_MS, {"purge": 2.0, "erasure": 1.0}, 100.0, 50.0, hours=12
    )
    assert check.verdict == p1h.RECORDED
    text = "\n".join(check.lines)
    assert "acme/big (1,000,000 rows): erasure, ready again after 400 s" in text
    assert "still building 1" in text
    assert "erasure 2.0, purge 4.0" in text
    assert "build statements 200.0 CPU-s a day; merges 100.0 CPU-s a day" in text


def test_windows_without_the_rebuild_counts_are_not_measured() -> None:
    check = p1h.check_window([state()], NOW_MS, None, 0.0, 0.0, hours=24)
    assert check.verdict == p1h.UNMEASURED
    assert any("--prometheus" in line for line in check.lines)


# The run, over a fake client


class _Result:
    def __init__(self, rows: list[dict[str, Any]]) -> None:
        self.column_names = list(rows[0]) if rows else []
        self.result_rows = [tuple(r.values()) for r in rows]


def state_row(namespace: str, **fields: Any) -> dict[str, Any]:
    """A row of the build's state read for a ready index of 1M rows."""
    row: dict[str, Any] = {
        "org": "acme",
        "namespace": namespace,
        "method": vi.HNSW,
        "method_age_ms": 0,
        "reset": NOW_MS - 600_000,
        "reset_pending": False,
        "build": vi.READY,
        "build_detail": json.dumps({"rows": 1_000_000, "graph_bytes": 1 << 20}),
        "build_age_ms": 30_000,
        "build_written_at": None,
        "reset_reason": vi.RESET_ERASURE,
        "purge_age_ms": None,
        "started_at_age_ms": 590_000,
        "dropped_at_age_ms": None,
        "ready_at_age_ms": 200_000,
        "audited_at_age_ms": 200_000,
    }
    return {**row, **fields}


class FakeCH:
    """A raw client over a two-replica cell whose numbers pass every check. It records
    each statement with its parameters and settings."""

    def __init__(self, *, cluster_known: bool = True) -> None:
        self.cluster_known = cluster_known
        self.calls: list[tuple[str, dict[str, Any], dict[str, Any]]] = []
        self.merges = [{"replica": "r1", "rows": 600_000, "seconds": 30.0, "cpu_s": 450.0}]
        self.passes = [{"seconds": 20.0}, {"seconds": 40.0}]

    def query(self, sql: str, parameters: Any = None, settings: Any = None) -> _Result:
        self.calls.append((sql, dict(parameters or {}), dict(settings or {})))
        assert sql.lstrip().upper().startswith(("SELECT", "WITH")), sql
        if "clusterAllReplicas" in sql and not self.cluster_known:
            raise RuntimeError("Code: 701. DB::Exception: Requested cluster 'default' not found")
        return _Result(self.answer(sql))

    def answer(self, sql: str) -> list[dict[str, Any]]:
        if "loom.memory_vector_state" in sql:
            return [state_row("mem")]
        if "loom.chunk_vector_state" in sql:
            return [state_row("docs")]
        if "loom.worker_status" in sql:
            return self.passes
        if "system.server_settings" in sql:
            return [
                {"replica": r, "name": name, "value": value}
                for r in ("r1", "r2")
                for name, value in (
                    ("vector_similarity_index_cache_size", 5 << 30),
                    ("max_build_vector_similarity_index_thread_pool_size", 16),
                )
            ]
        if "system.metrics" in sql:
            return [{"replica": "r1", "bytes": 1 << 30}, {"replica": "r2", "bytes": 1 << 29}]
        if "system.parts" in sql:
            return [{"replica": "r1", "parts": 6}, {"replica": "r2", "parts": 6}]
        if "AS churn" in sql:
            return [{"churn": 2}]
        if "'MergeParts'" in sql:
            return self.merges
        if "'NewPart'" in sql:
            return [{"writer": "pg_batch.flush", "parts": 864}]
        if "Exception" in sql:
            return []
        if "system.query_log" in sql:
            return [
                {"replica": "r1", "build": 0, "statements": 50, "misses": 3, "cpu_s": 2.0},
                {"replica": "r1", "build": 1, "statements": 1440, "misses": 2, "cpu_s": 90.0},
                {"replica": "r2", "build": 0, "statements": 40, "misses": 4, "cpu_s": 1.5},
            ]
        if "AS now_ms" in sql:
            return [{"now_ms": NOW_MS}]
        raise AssertionError(f"unexpected statement: {sql}")


@pytest.fixture
def prometheus(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """The Prometheus queries the run sent, each answered with one purge a day."""
    sent: list[str] = []

    def query(url: str, promql: str) -> list[dict[str, Any]]:
        sent.append(promql)
        return [{"metric": {"reason": "purge"}, "value": [0, "1"]}]

    monkeypatch.setattr(p1h, "prometheus_query", query)
    return sent


def test_a_run_prints_each_check_and_exits_0_when_all_pass(
    capsys: pytest.CaptureFixture[str], prometheus: list[str]
) -> None:
    code = p1h.main(["--prometheus", "http://prom:9090", "--prometheus-job", "loom"], ch=FakeCH())
    out = capsys.readouterr().out
    assert code == 0, out
    for name in ("(a)", "(b)", "(c)", "(d)"):
        assert name in out
    assert out.rstrip().endswith("verdict PASS")
    assert prometheus == [
        'sum by (reason) (increase(loom_vector_index_builds_total{index="memory_vectors",'
        'job="loom"}[24h]))'
    ]


def test_every_system_table_is_read_on_every_replica() -> None:
    fake = FakeCH()
    p1h.main([], ch=fake)
    system = [(sql, s) for sql, _, s in fake.calls if "system." in sql]
    assert system
    for sql, sent in system:
        assert "clusterAllReplicas('default', system." in sql, sql
        assert sent["skip_unavailable_shards"] == 0
    assert all(s["log_comment"] == p1h.TAG for _, _, s in fake.calls)


def test_a_failed_check_exits_1() -> None:
    fake = FakeCH()
    fake.passes = [{"seconds": PASS_BUDGET_SECONDS + 1}]
    assert p1h.main([], ch=fake) == 1


def test_a_check_with_nothing_to_judge_exits_2(capsys: pytest.CaptureFixture[str]) -> None:
    fake = FakeCH()
    fake.merges = []
    assert p1h.main([], ch=fake) == 2
    assert capsys.readouterr().out.rstrip().endswith("verdict NOT MEASURED")


def test_a_read_that_fails_leaves_its_check_not_measured(
    capsys: pytest.CaptureFixture[str],
) -> None:
    class Broken(FakeCH):
        def answer(self, sql: str) -> list[dict[str, Any]]:
            if "loom.worker_status" in sql:
                raise RuntimeError("Code: 60. DB::Exception: Unknown table")
            return super().answer(sql)

    assert p1h.main([], ch=Broken()) == 2
    assert "could not read: RuntimeError: Code: 60" in capsys.readouterr().out


def test_documents_reads_only_the_document_half_of_the_cache_check(
    capsys: pytest.CaptureFixture[str], prometheus: list[str]
) -> None:
    fake = FakeCH()
    code = p1h.main(["--documents", "--prometheus", "http://prom:9090"], ch=fake)
    out = capsys.readouterr().out
    assert code == 0, out
    assert "(c)" in out and not any(name in out for name in ("(a)", "(b)", "(d)"))
    assert "memory build reads" not in out
    assert prometheus == []
    for sql, params, _ in fake.calls:
        assert sql != p1h.NOW
        for name in ("memory_vector", "worker_status", "MergeParts", "NewPart"):
            assert name not in sql, sql
        assert params.get("tables", ["chunk_vectors"]) == ["chunk_vectors"]
        assert params.get("with_build", 0) == 0


def test_a_server_without_the_cluster_is_read_alone(capsys: pytest.CaptureFixture[str]) -> None:
    fake = FakeCH(cluster_known=False)
    p1h.main(["--documents"], ch=fake)
    assert "does not know cluster 'default'" in capsys.readouterr().out
    read_alone = [sql for sql, _, _ in fake.calls if "clusterAllReplicas" not in sql]
    assert any("FROM system.server_settings" in sql for sql in read_alone)


def test_the_hours_bound_the_window(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit):
        p1h.main(["--hours", "0"], ch=FakeCH())
    fake = FakeCH()
    p1h.main(["--hours", "6"], ch=fake)
    assert {p["hours"] for _, p, _ in fake.calls if "hours" in p} == {6}


@pytest.mark.skipif(clickhouse_local.CLICKHOUSE is None, reason="needs the clickhouse binary")
def test_every_statement_parses() -> None:
    params = {
        "hours": 24,
        "db": "loom",
        "table": "memory_vectors",
        "tables": ["chunk_vectors"],
        "qualified": "loom.memory_vectors",
        "chunks": "loom.chunk_vectors",
        "build": "worker.memory_vector_index",
        "with_build": 1,
        "worker": "memory_vector_index",
    }
    for sql in p1h.STATEMENTS:
        bound = {k: v for k, v in params.items() if "{" + k + ":" in sql}
        for text in (sql, p1h.on_every_replica(sql, "default")):
            assert clickhouse_local.run([], f"SELECT explain FROM (EXPLAIN AST {text})", bound)

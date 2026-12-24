"""bench/documents_scale_ladder.py, its fits and its local stack: the corpus generators
against their reference rows, the chunk count draw, the power-law fit, the verdicts, the
disk guard and the stack's cleanup. No server, no store and no spend; the SQL cases run on
clickhouse-local and skip without it."""

from __future__ import annotations

import argparse
import json
import math
import random
import statistics
import subprocess
from types import SimpleNamespace
from typing import Any

import pytest

from bench import documents_scale_fit as fits
from bench import documents_scale_ladder as ladder
from bench import documents_scale_ladder_local as local
from server.knowledge.domain.document_heads import CONTENT_BYTES, HEAD_FIELDS
from server.knowledge.store.documents import DOCUMENT_COLUMNS
from tests.unit.clickhouse_local import CLICKHOUSE, ddl, run

needs_clickhouse = pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
NS = "docs-1000"


def _as_json(value: Any) -> Any:
    return json.loads(json.dumps(value))


def _insert(table: str, columns: dict[str, str], rows: str) -> str:
    return (
        f"INSERT INTO loom.{table} ({', '.join(columns)}) "
        f"SELECT {', '.join(columns.values())} FROM ({rows})"
    )


# --- the corpus ---------------------------------------------------------------------------


def test_the_reference_rows_are_a_function_of_the_row_number() -> None:
    assert ladder.document(7, NS) == ladder.document(7, NS)
    assert [ladder.chunk_count(d) for d in range(50)] == [ladder.chunk_count(d) for d in range(50)]
    assert ladder.doc_id(1) != ladder.doc_id(2)
    # every column a ClickHouse read of a document returns
    assert list(ladder.document(0, NS)) == list(DOCUMENT_COLUMNS)


def test_a_head_is_the_reference_row_without_its_text() -> None:
    for d in (1, ladder.BLOB_EVERY):
        got = ladder.head(d, NS)
        assert set(got) == {*HEAD_FIELDS, CONTENT_BYTES}
        assert got[CONTENT_BYTES] == len(f"Document {d}")
        assert got["source_uri"] == f"ladder/doc{d}"
    assert ladder.head(ladder.BLOB_EVERY, NS)["blob_path"] == f"ladder/{ladder.BLOB_EVERY}.pdf"
    assert ladder.head(1, NS)["blob_path"] == ""


def test_chunk_counts_follow_a_log_normal_of_median_four_and_mean_eight() -> None:
    counts = [ladder.chunk_count(d) for d in range(100_000)]
    assert abs(statistics.median(counts) - 4) <= 1
    assert abs(statistics.mean(counts) - 8) <= 1
    assert max(counts) <= ladder.MAX_CHUNKS
    assert min(counts) >= 1


@needs_clickhouse
def test_the_sql_chunk_draw_is_the_reference_draw() -> None:
    got = run([], f"SELECT number AS d, {ladder.K_SQL} AS k FROM numbers(1000) ORDER BY d")
    assert [r["k"] for r in got] == [ladder.chunk_count(d) for d in range(1000)]


@needs_clickhouse
def test_the_documents_load_writes_the_reference_rows() -> None:
    setup = [
        "SET output_format_json_quote_64bit_integers = 0",
        ddl("documents"),
        _insert("documents", ladder.DOCUMENT_COLUMNS, "SELECT number AS d FROM numbers(12)"),
    ]
    got = run(
        setup,
        f"SELECT {', '.join(DOCUMENT_COLUMNS)} FROM loom.documents "
        "ORDER BY toUInt64(substring(source_uri, 11))",
        {"org": ladder.ORG, "ns": NS},
    )
    assert got == [_as_json(ladder.document(d, NS)) for d in range(12)]


@needs_clickhouse
def test_a_chunk_vector_is_its_clusters_centre_plus_noise() -> None:
    # every centre the same unit vector: a chunk's cosine to it is its vector's sum over the
    # root of the dimension
    centre = f"arrayMap(j -> toFloat32(1 / sqrt({ladder.EMBED_DIM})), range({ladder.EMBED_DIM}))"
    setup = [
        f"CREATE DATABASE {ladder.SCRATCH_DB}",
        f"CREATE TABLE {ladder.SCRATCH_DB}.centres (k UInt32, v Array(Float32)) "
        "ENGINE = MergeTree ORDER BY k",
        f"INSERT INTO {ladder.SCRATCH_DB}.centres SELECT number, {centre} "
        f"FROM numbers({ladder.CLUSTERS})",
        "SET enable_quantized_codec = 1",
        ddl("chunks"),
        _insert("chunks", ladder.CHUNK_COLUMNS, ladder.chunk_rows_sql(0, 3)),
    ]
    got = run(
        setup,
        "SELECT length(embedding) AS dim, "
        "sqrt(arraySum(arrayMap(x -> toFloat64(x) * x, embedding))) AS norm, "
        f"arraySum(arrayMap(x -> toFloat64(x), embedding)) / sqrt({ladder.EMBED_DIM}) AS cos, "
        "length(content) AS chars FROM loom.chunks",
        {"org": ladder.ORG, "ns": NS},
    )
    assert len(got) == sum(ladder.chunk_count(d) for d in range(3))
    for r in got:
        assert r["dim"] == ladder.EMBED_DIM
        assert abs(r["norm"] - 1) < 0.01
        assert 0.74 < r["cos"] < 0.82
        assert r["chars"] > 1000


# --- the fit ------------------------------------------------------------------------------


@pytest.mark.parametrize("b", [0.0, 0.2, 1.0, 1.3])
def test_the_fit_recovers_the_exponent_and_its_interval_covers_it(b: float) -> None:
    ns = [1e5, 3e5, 1e6, 3e6, 1e7]
    covered = 0
    for seed in range(200):
        rng = random.Random(f"{b}:{seed}")
        pts = [(n, 5 * n**b * math.exp(rng.gauss(0, 0.03))) for n in ns]
        got = fits.fit("x", "chunk_rows", pts)
        assert got.status == "fit" and got.b is not None and got.ci95 is not None
        assert abs(got.b - b) < 0.05
        covered += got.ci95[0] <= b <= got.ci95[1]
    # a 95% interval: about 190 of 200 draws
    assert 180 <= covered <= 199


def test_a_figure_is_not_fit_on_too_few_points_or_too_short_a_span() -> None:
    assert fits.fit("x", "documents", [(1e5, 1), (1e6, 2)]).status.startswith("not fit: 2")
    narrow = fits.fit("x", "documents", [(1e5, 1), (2e5, 2), (5e5, 3)])
    assert narrow.status == "not fit: the points span less than a decade"
    # a zero or missing value is not a point
    assert fits.fit("x", "documents", [(1e5, 0), (1e6, 1), (1e7, 2)]).status.startswith("not fit")


def test_the_fit_names_where_it_crosses_its_bar_and_flags_a_steep_cost() -> None:
    got = fits.fit("x", "documents", [(1e4, 1e4), (1e5, 1e5), (1e6, 1e6)], kind="cost", bar=1e8)
    assert got.crosses_bar_at == pytest.approx(1e8)
    assert got.at_target == pytest.approx(fits.TARGET_DOCUMENTS)
    assert got.flag == ""
    steep = fits.fit("x", "documents", [(1e4, 1e4), (1e5, 1e6), (1e6, 1e8)], kind="cost")
    assert steep.flag.startswith("b 2.00 is above")
    flat = fits.fit("x", "chunk_rows", [(1e4, 9), (1e5, 9), (1e6, 9)], bar=250)
    assert flat.crosses_bar_at is None


def test_a_later_point_outside_the_earlier_fit_is_a_finding() -> None:
    earlier = fits.fit("x", "documents", [(1e5, 1e5 * 1.01), (1e6, 1e6 * 0.99), (1e7, 1e7)])
    again = fits.from_json(_as_json(fits.as_json([earlier])))
    assert again == [earlier]
    later = fits.fit("x", "documents", [(1e8, 1e8), (1e9, 1e11)])
    got = fits.predictions(again, [later])
    assert [c.verdict for c in got] == ["pass", "fail"]
    assert "finding" in got[1].detail


# --- the verdicts -------------------------------------------------------------------------


def _row(leg: str, docs: int, authority: str = "postgres", **kw: Any) -> dict[str, Any]:
    point = ladder.Point(docs, docs).as_json()
    return {"leg": leg, "authority": authority, "point": point, **kw}


def _by_name(checks: list[fits.Check]) -> dict[str, fits.Check]:
    return {c.criterion: c for c in checks}


def test_a_leg_fails_on_an_error_or_a_missing_row_and_records_what_it_could_not_run() -> None:
    heads = {"head_bytes": 600}
    rows = [
        _row("postgres-bytes", 1000, at_rest=heads, after_ingest=heads),
        _row("method-exact", 1000, error="502: upstream"),
        _row("namespace-erasure", 1000, status="completed", residue={"loom.chunks": 0}),
        _row("namespace-erasure", 3000, status="completed", residue={"loom.chunks": 3}),
        _row("org-deletion", 3000, not_run="org.delete needs a cell's directory"),
    ]
    legs = ["postgres-bytes", "method-exact", "ingest", "org-deletion"]
    got = _by_name(fits.verdicts("L", rows, {"postgres": []}, legs=legs))
    assert got["postgres postgres-bytes answers"].verdict == "pass"
    assert got["postgres method-exact answers"].verdict == "fail"
    assert got["postgres method-exact answers"].detail == "docs-1000: 502: upstream"
    assert got["postgres ingest answers"].detail == "no row"
    assert got["postgres org-deletion answers"].verdict == "recorded"
    assert got["postgres namespace-erasure docs-1000 zero residue"].verdict == "pass"
    assert got["postgres namespace-erasure docs-3000 zero residue"].verdict == "fail"
    assert "postgres org-deletion docs-3000 zero residue" not in got
    assert got["postgres head bytes at_rest docs-1000"].verdict == "pass"
    assert got["postgres fits produced"].verdict == "fail"
    assert got["postgres latencies"].verdict == "recorded"


def test_a_hosted_rung_judges_the_methods_against_the_search_bars() -> None:
    fast = {"p99_ms": 90, "failed": {}}

    def rates(one: dict[str, Any], ten: dict[str, Any]) -> list[dict[str, Any]]:
        return [{"rate": 1.0, **one}, {"rate": 10.0, **ten}]

    rows = [
        _row("method-hnsw", 1000, "clickhouse", rates=rates(fast, fast), recall_at_10=0.97),
        _row("method-ivf", 1000, "clickhouse", rates=rates({**fast, "p99_ms": 300}, fast)),
        _row("method-hnsw", 3000, "clickhouse", refused="over budget", refusal_recorded=True),
        _row(
            "method-exact",
            1000,
            "clickhouse",
            rates=rates({**fast, "failed": {"504:TIMEOUT": 2}}, fast),
        ),
        _row("method-codes-first", 1000, "clickhouse", rates=rates(fast, fast)),
    ]
    got = _by_name(fits.verdicts("H1", rows, {}, legs=[]))
    assert got["clickhouse hnsw docs-1000"].verdict == "pass"
    assert got["clickhouse ivf docs-1000"].detail == "p99 300 ms at 1/s; recall@10 None"
    assert got["clickhouse hnsw docs-3000"].verdict == "recorded"
    assert got["clickhouse exact docs-1000"].verdict == "pass"
    assert got["clickhouse codes_first docs-1000"].verdict == "pass"
    assert got["clickhouse ingest at the largest base"].verdict == "fail"


def test_postgres_ingest_is_held_to_clickhouse_only_at_the_same_base() -> None:
    rows = [
        _row("ingest", 1000, "clickhouse", docs_per_s=100),
        _row("ingest", 3000, "clickhouse", docs_per_s=95),
        _row("ingest", 1000, docs_per_s=90),
        _row("ingest", 3000, docs_per_s=70),
    ]
    got = _by_name(fits.verdicts("H1", rows, {}, legs=[]))
    assert got["clickhouse ingest at the largest base"].verdict == "pass"
    assert got["postgres ingest at the largest base"].verdict == "fail"
    assert got["postgres ingest docs-1000 against clickhouse-only"].verdict == "pass"
    assert got["postgres ingest docs-3000 against clickhouse-only"].verdict == "fail"


# --- a point ------------------------------------------------------------------------------


def test_the_ivf_leg_runs_first_and_recall_is_read_against_the_exact_answers(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any
) -> None:
    order: list[str] = []
    hits = {
        "exact": {0: [("a", 0), ("b", 0)]},
        "ivf": {0: [("a", 0), ("c", 0)]},
        "hnsw": {0: [("b", 0), ("a", 0)]},
    }

    def method_leg(lad: ladder.Ladder, point: ladder.Point, method: str) -> dict[str, Any]:
        order.append(method)
        lad.answers.setdefault(point.namespace, {})[method] = hits[method]
        return lad.row(fits.leg_of(method), point, rates=[])

    monkeypatch.setattr(ladder, "method_leg", method_leg)
    monkeypatch.setattr(ladder, "load", lambda stores, point, guard: {})
    monkeypatch.setattr(ladder, "store_bytes", lambda stores, point: {})
    monkeypatch.setattr(ladder, "post", lambda stores, op, body: None)
    version = SimpleNamespace(result_rows=[["26.1"]])
    ch = SimpleNamespace(query=lambda sql, **kw: version)
    stores = ladder.Stores(ch, "", "http://x", "clickhouse")
    out = tmp_path / "smoke.json"
    lad = ladder.Ladder(
        ladder.RUNGS["smoke"], stores, 1.0, str(out), {"rows": []}, ladder.Guard("/")
    )
    ladder.run_point(lad, ladder.Point(1000, 1000), ["method-exact", "method-hnsw", "method-ivf"])
    assert order == ["ivf", "exact", "hnsw"]
    saved = {r["leg"]: r for r in json.loads(out.read_text())["rows"]}
    assert saved["method-ivf"]["recall_at_10"] == 0.5
    assert saved["method-hnsw"]["recall_at_10"] == 1.0
    assert "recall_at_10" not in saved["method-exact"]


# --- the guard ----------------------------------------------------------------------------


def _guard(free_gb: float, memory_gb: float = 30.0) -> ladder.Guard:
    def statvfs(_path: str) -> Any:
        return SimpleNamespace(f_bavail=int(free_gb * ladder.GB / 4096), f_frsize=4096)

    return ladder.Guard("/", statvfs=statvfs, meminfo=lambda: memory_gb)


def test_the_guard_refuses_a_point_the_free_disk_does_not_hold() -> None:
    points = [ladder.Point(10**5, 10**5), ladder.Point(10**6, 10**6)]
    need = ladder.DISK_STOP_GB + ladder.peak_bytes(points[-1]) / ladder.GB
    _guard(need + 1).start(points)
    with pytest.raises(SystemExit, match="lower --chunks"):
        _guard(need - 1).start(points)
    with pytest.raises(SystemExit, match="memory available"):
        _guard(need + 1, memory_gb=2).start(points)


def test_the_guard_stops_a_load_below_its_floors() -> None:
    _guard(ladder.DISK_STOP_GB + 1).check()
    with pytest.raises(SystemExit, match="the load stopped"):
        _guard(ladder.DISK_STOP_GB - 1).check()
    with pytest.raises(SystemExit, match="the load stopped"):
        _guard(100, memory_gb=ladder.MEMORY_STOP_GB - 1).check()


# --- the local stack ----------------------------------------------------------------------


def _args() -> argparse.Namespace:
    p = argparse.ArgumentParser()
    local.add_local_args(p)
    return p.parse_args([])


def test_a_failed_start_removes_everything_the_stack_started_by_its_exact_name() -> None:
    calls: list[list[str]] = []

    def fake_run(cmd: list[str], **kw: Any) -> Any:
        calls.append(cmd)
        if cmd[-1] == "migrate":
            raise subprocess.CalledProcessError(1, cmd)
        return SimpleNamespace(returncode=0)

    stack = local.LocalStack("postgres", _args(), run=fake_run, spawn=pytest.fail)
    with pytest.raises(subprocess.CalledProcessError), stack:
        pass
    assert calls[-3:] == [
        ["docker", "rm", "-f", "-v", stack.pg_name],
        ["docker", "network", "rm", f"{stack.pg_name}-net"],
        ["docker", "rm", "-f", "-v", stack.ch_name],
    ]
    assert stack.started == []


def test_a_server_that_never_serves_still_leaves_no_container(
    tmp_path: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(local.time, "sleep", lambda _s: None)
    calls: list[list[str]] = []
    args = _args()
    args.server_log_dir = str(tmp_path)

    def fake_run(cmd: list[str], **kw: Any) -> Any:
        calls.append(cmd)
        return SimpleNamespace(returncode=0)

    exited = SimpleNamespace(poll=lambda: 1, pid=0)
    stack = local.LocalStack(
        "clickhouse",
        args,
        run=fake_run,
        spawn=lambda *a, **k: exited,
        healthy=lambda url, label: False,
    )
    with pytest.raises(SystemExit, match="did not serve"), stack:
        pass
    assert calls[-1] == ["docker", "rm", "-f", "-v", stack.ch_name]
    assert not any("network" in c for c in calls)


def test_the_server_gets_none_of_the_callers_loom_settings(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("LOOM_CH_HOST", "elsewhere")
    monkeypatch.setenv("PATH", "/bin")
    env = local.child_env({"LOOM_CH_PORT": "1"})
    assert "LOOM_CH_HOST" not in env
    assert (env["LOOM_CH_PORT"], env["PATH"]) == ("1", "/bin")

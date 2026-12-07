"""bench/documents_scale.py: the own-store check, the loader's columns, the bars and the
"not built" answer. No server, no store, no spend."""

from __future__ import annotations

import json
import random
from datetime import UTC, datetime
from typing import Any

import httpx
import pytest

from bench import documents_scale as ds
from bench.scale_load import flush_logs
from server.knowledge.domain.chunking import Chunk
from server.knowledge.store.chunks import build_chunk_rows


class _Result:
    def __init__(self, rows: list[tuple[Any, ...]]) -> None:
        self.result_rows = rows


class _Store:
    """A ClickHouse client whose every count is `counts[table]`, recording its writes."""

    def __init__(self, counts: dict[str, int]) -> None:
        self.counts = counts
        self.commands: list[str] = []

    def query(self, sql: str, parameters: dict[str, Any] | None = None) -> _Result:
        table = sql.split("FROM loom.")[1].split()[0]
        return _Result([(self.counts.get(table, 0),)])

    def command(self, sql: str, **_kw: Any) -> None:
        self.commands.append(sql)


def _run() -> ds.Run:
    return ds.Run("http://x", {}, None, ds.SIZES["fifth"], 1.0, random.Random(0), {})


def _serve(monkeypatch: pytest.MonkeyPatch, answer: dict[str, Any]) -> None:
    """Every request the harness sends through `httpx.Client` gets `answer`."""
    client = httpx.Client
    transport = httpx.MockTransport(lambda request: httpx.Response(200, json=answer))
    monkeypatch.setattr(
        ds.httpx, "Client", lambda **kw: client(transport=transport, base_url=kw["base_url"])
    )


def _measured(rate: float = 1.0, p95: float = 100.0, **statement: Any) -> dict[str, Any]:
    reads = {"statements": 1, "max_read_rows": 0, "max_read_bytes": 0, "p95_ms": 1.0}
    return {"rate": rate, "p95_ms": p95, "failed": {}, "statement": {**reads, **statement}}


@pytest.mark.parametrize("table", ["memory", "documents", "chunks", "chunk_supersessions"])
def test_the_loader_refuses_a_clickhouse_that_holds_other_rows(table: str) -> None:
    # A defect that dropped one table's check would let the run merge and alter a store
    # that serves another organization.
    store = _Store({table: 7})
    with pytest.raises(SystemExit, match="7 .*other orgs"):
        ds.own_document_stores(store)
    ds.own_document_stores(_Store({}))  # only the harness's own rows: accepted


def test_a_partial_load_is_refused_and_a_whole_one_is_not_loaded_again() -> None:
    shape = ds.SIZES["fifth"]
    whole = _Store({"chunks": shape.chunk_rows})
    assert ds.ensure_loaded(whole, shape) is None
    assert whole.commands == []
    with pytest.raises(SystemExit, match="start from an empty store"):
        ds.ensure_loaded(_Store({"chunks": 5}), shape)


def test_generated_rows_have_the_columns_the_row_builder_writes() -> None:
    # Fails when `build_chunk_rows` gains a column the loader lacks: a loaded chunk would
    # then read that column's default where a served one holds a value.
    built = build_chunk_rows(
        org="o",
        namespace="n",
        source_uri="u",
        title="t",
        chunks=[Chunk(idx=0, text="x", char_start=0, section_path=(), section_idx=0)],
        contexts=["t"],
        embeddings=[[0.0]],
        tags=[],
        metadata="{}",
        doc_version=1,
        revision=1,
        doc_format="",
        embedding_model="m",
        embedding_dim=1,
        now=datetime.now(UTC),
        author={"agent": "-", "user_id": "-", "session_id": "-", "source_class": "asserted"},
    )
    assert set(ds.CHUNK_COLUMNS) == set(built[0])


def test_the_planted_literals_and_the_vocabulary_are_what_the_sql_spells() -> None:
    # The literal leg searches for what `literals` returns and every leg for words of
    # `word`: a twin that drifted from the SQL would search for text no chunk holds.
    assert len({ds.word(i) for i in range(ds.VOCABULARY)}) == ds.VOCABULARY
    assert ds.word(0) == "bababa" and "'ba','be'" in ds._WORD_SQL
    uuid, setting, code, line = ds.literals(20_000)
    assert uuid == "d9798cdf-31c0-2d86-b8b8-1cc119d94836"  # the md5 of "20000", as a UUID
    assert (setting, code) == ("max-retry-window-20000", "ERR_SCALE_20000")
    assert line == '"worker 20000 stopped after 18 retries"'
    assert set(ds.query_text(random.Random(3)).split()) <= {
        ds.word(i) for i in range(ds.VOCABULARY)
    }


def test_the_shape_is_the_declared_counts() -> None:
    full = ds.SIZES["full"]
    assert (full.a_chunks, full.largest_chunks, full.b_chunks) == (1_500_000, 500_000, 300_000)
    assert (full.b_supersessions, full.c_supersessions) == (120_000, 1_000_000)
    # a's live chunks, b's live and 600,000 retired, and b0's
    assert full.chunk_rows == 1_500_000 + 900_000 + 300_000
    rows = ds._rows_sql(0, 10, 4, 3)
    assert "if(d < 4, 0, 1 + (d - 4) % 11)" in rows and "range(15)" in rows


def test_a_missed_bar_exits_non_zero(monkeypatch: pytest.MonkeyPatch, tmp_path: Any) -> None:
    # The exit code is what a caller gates on: a miss that only printed would pass.
    shape = ds.SIZES["full"]
    semantic = ds.CASES["semantic"][0]
    assert ds.judge(semantic, shape, _measured(p95=2500.0)) == []
    assert ds.judge(semantic, shape, _measured(p95=2501.0)) == ["p95 2501.0 ms is over 2,500 ms"]
    over = _measured(max_read_bytes=1024 * 1_500_000 + 1, max_read_rows=1_650_001)
    assert len(ds.judge(semantic, shape, over)) == 2  # the bytes and the rows a live chunk
    assert ds.judge(semantic, shape, _measured(statements=0)) == [
        "no statement with `ORDER BY distance ASC` ran"
    ]

    results = iter(
        [{"rates": [], "misses": ["at 1 a second: p95 over"]}, {"rates": [], "misses": []}]
    )
    monkeypatch.setattr(ds, "ch_client", lambda env: _Store({"chunks": shape.chunk_rows}))
    monkeypatch.setattr(ds, "own_document_stores", lambda ch: None)  # the corpus is loaded
    monkeypatch.setattr(ds, "free_server", lambda base_url: {"build": "b"})
    monkeypatch.setattr(ds, "allow_rate", lambda base_url, rate: None)
    monkeypatch.setattr(ds, "registered_workers", lambda: set())
    monkeypatch.setattr(ds, "run_case", lambda run, case, workers, keep: next(results))
    argv = ["--size", "full", "--base-url", "http://x", "--env", str(tmp_path / "none")]
    out = ["--out", str(tmp_path / "r.json")]
    assert ds.main([*argv, *out, "--leg", "semantic"]) == 1
    assert ds.main([*argv, *out, "--leg", "lexical"]) == 0
    # the second run kept the first one's row in the file
    assert set(json.loads((tmp_path / "r.json").read_text())["legs"]) == {"semantic", "lexical"}


def test_one_system_log_is_flushed_alone() -> None:
    # After ten searches a second a flush of every system log can outlast ClickHouse's
    # limit, which fails the leg after its searches ran: a leg flushes the query log only.
    store = _Store({})
    flush_logs(store, log="query_log")
    flush_logs(store)
    assert store.commands == ["SYSTEM FLUSH LOGS query_log", "SYSTEM FLUSH LOGS"]


def test_a_server_on_a_paid_embedder_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    # The run is free: a server that would embed each query with a provider must not start it.
    health = {"embedding_model": "text-embedding-3-large", "build_commit": "b"}
    monkeypatch.setattr(ds.httpx, "get", lambda url, timeout: httpx.Response(200, json=health))
    with pytest.raises(SystemExit, match="LOOM_EMBEDDING_MODEL=fake-ngram-3072"):
        ds.free_server("http://x")
    health["embedding_model"] = "fake-ngram-3072"
    assert ds.free_server("http://x") == {"build": "b", "embedding_model": "fake-ngram-3072"}


def test_ten_a_second_allows_three_times_the_bar_and_no_failure() -> None:
    shape = ds.SIZES["full"]
    hybrid = ds.CASES["hybrid"][0]
    assert ds.judge(hybrid, shape, _measured(rate=10.0, p95=12_000.0)) == []
    assert ds.judge(hybrid, shape, _measured(rate=10.0, p95=12_001.0)) == [
        "p95 12001.0 ms is over 12,000 ms"
    ]
    failed = {**_measured(rate=10.0), "failed": {"429:RATE_LIMITED": 2}}
    assert ds.judge(hybrid, shape, failed) == ["requests failed: {'429:RATE_LIMITED': 2}"]
    # at one a second too: a leg whose every request failed has a p95 of zero
    assert ds.judge(hybrid, shape, {**failed, "rate": 1.0, "p95_ms": 0.0}) == [
        "requests failed: {'429:RATE_LIMITED': 2}"
    ]


def test_a_leg_whose_field_is_ignored_reports_not_built(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path: Any
) -> None:
    # A build without the field would otherwise be measured as an unfiltered search and
    # pass or miss a bar that is not its own.
    recent = ds.CASES["recent"][0]
    assert ds.not_built(recent, {"ignored_args": ["order"], "results": []}, set()) == (
        "the build ignores order"
    )
    assert ds.not_built(recent, {"results": []}, set()) == ""
    hit_read = ds.CASES["hit-read"][0]
    assert ds.not_built(hit_read, {"results": [{"source_uri": "u"}]}, set()) == (
        "a hit carries no source_modified_at"
    )
    purge = ds.CASES["purge"][0]
    assert "not registered" in ds.not_built(purge, {"results": []}, {"knowledge_ingest"})
    assert ds.not_built(purge, {"results": []}, {ds.PURGE_WORKER}) == ""

    # the whole leg, against a server that answers the probe with the field ignored
    _serve(monkeypatch, {"results": [], "ignored_args": ["order"]})
    monkeypatch.setattr(ds, "registered_workers", lambda: set())
    result: dict[str, Any] = {"legs": {}}
    assert ds.run_legs(_run(), ["recent"], str(tmp_path / "r.json"), result) == 0
    assert "recent: not built (the build ignores order)" in capsys.readouterr().out
    assert result["legs"]["recent"] == {"not_built": "the build ignores order"}


def test_a_run_cut_short_keeps_the_rates_it_measured(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any
) -> None:
    # A leg is ten minutes: a failure in its second rate must not lose the first.
    def measure(run: ds.Run, case: ds.Case, rate: float) -> dict[str, Any]:
        if rate > 1:
            raise RuntimeError("the store stopped answering")
        return _measured(rate=rate)

    _serve(monkeypatch, {"results": []})
    monkeypatch.setattr(ds, "registered_workers", lambda: set())
    monkeypatch.setattr(ds, "measure_case", measure)
    out = tmp_path / "r.json"
    with pytest.raises(RuntimeError):
        ds.run_legs(_run(), ["hybrid"], str(out), {"legs": {}})
    kept = json.loads(out.read_text())["legs"]["hybrid"]
    assert [m["rate"] for m in kept["rates"]] == [1.0] and kept["misses"] == []


def test_the_fifth_size_scales_the_bars() -> None:
    full, fifth = ds.SIZES["full"], ds.SIZES["fifth"]
    # a time bar is one fifth plus 150 ms
    assert [fifth.time_bar(ms) for ms in (2500, 1000, 4000, 1500, 500)] == [650, 350, 950, 450, 250]
    assert full.time_bar(2500) == 2500
    # every count is one fifth, so a bar on rows or bytes is too
    for count in ("a_chunks", "largest_chunks", "b_chunks", "b_supersessions", "c_supersessions"):
        assert getattr(fifth, count) * 5 == getattr(full, count)
    semantic = ds.CASES["semantic"][0]
    at_full_bar = _measured(max_read_bytes=1024 * full.a_chunks, max_read_rows=full.a_chunks)
    assert ds.judge(semantic, full, at_full_bar) == []
    assert ds.judge(semantic, fifth, at_full_bar) == [
        "read_bytes 1,536,000,000 is over 307,200,000",
        "read_rows 1,500,000 is over 330,000",
    ]
    assert ds.judge(semantic, fifth, _measured(p95=651.0)) == ["p95 651.0 ms is over 650 ms"]


def test_a_baseline_replaces_the_fixed_bars() -> None:
    # The purge's second row is judged against b loaded without retired versions.
    applied = ds.CASES["purge"][1]
    base = _measured(p95=100.0, max_read_rows=1000)
    assert ds.judge(applied, ds.SIZES["full"], _measured(p95=120.0, max_read_rows=1050), base) == []
    assert ds.judge(applied, ds.SIZES["full"], _measured(p95=121.0, max_read_rows=1051), base) == [
        "read_rows 1,051 is over 1.05 times the baseline's (1,050)",
        "p95 121.0 ms is over 120 ms",
    ]


def test_every_leg_of_the_command_line_is_built() -> None:
    assert set(ds.LEGS) == set(ds.CASES) | set(ds.SPECIAL)
    names = [case.name for cases in ds.CASES.values() for case in cases]
    assert len(names) == len(set(names))

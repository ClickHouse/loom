"""Tests for the read-latency harness's own logic — no server, no spend. The load and the
query-log statements run on clickhouse-local when it is installed."""

from __future__ import annotations

import argparse
import asyncio
import random
import socket
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from bench import search_speed
from bench.search_speed import (
    CONSUMER,
    Timings,
    load,
    payload,
    report,
    serial_depth,
    stage_ms,
    statements,
)
from tests.unit import clickhouse_local
from tests.unit.clickhouse_local import ddl, view

needs_local = pytest.mark.skipif(clickhouse_local.CLICKHOUSE is None, reason="clickhouse-local")


def test_serial_depth_counts_the_longest_chain_of_statements_one_after_another() -> None:
    assert serial_depth([]) == 0
    # Three statements at once wait for one round of statements.
    assert serial_depth([(0.0, 1.0), (0.1, 1.2), (0.2, 0.9)]) == 1
    # Three after one another, in any order.
    assert serial_depth([(2.0, 3.0), (0.0, 1.0), (1.0, 2.0)]) == 3
    # Two parallel legs, the second of them followed by two more reads.
    assert serial_depth([(0.0, 5.0), (0.0, 1.0), (1.5, 2.0), (2.5, 3.0)]) == 3


def test_stage_ms_reads_the_retrieval_work_clock() -> None:
    answer = {"retrieval_work": {"stage_ms": {"embed": 7, "bodies": 25.5, "note": "x"}}}
    assert stage_ms(answer) == {"embed": 7.0, "bodies": 25.5}
    assert stage_ms({}) == {}


class _Local:
    """A client over clickhouse-local with the tables a load writes, kept under `path`."""

    def __init__(self, path: Path) -> None:
        self.path = path
        tables = [ddl("memory"), ddl("memory_versions"), view("memory_versions_mv")]
        clickhouse_local.run([*clickhouse_local.EMBEDDINGS, *tables], "SELECT 1", path=path)

    def command(self, sql: str, settings: dict[str, Any] | None = None) -> None:
        clickhouse_local.run([sql], "SELECT 1", path=self.path)

    def query(self, sql: str, parameters: dict[str, Any] | None = None) -> Any:
        rows = clickhouse_local.run([], sql, parameters, path=self.path)
        return SimpleNamespace(result_rows=[list(r.values()) for r in rows])

    def rows(self, sql: str) -> list[dict[str, Any]]:
        return clickhouse_local.run([], sql, path=self.path)


@needs_local
def test_load_writes_each_namespace_s_keys_with_vectors_of_their_own(tmp_path: Path) -> None:
    ch = _Local(tmp_path / "ch")

    load(argparse.Namespace(sizes="4,6", batch=4), ch=ch)

    keys = ch.rows(
        "SELECT namespace, count() AS n, uniqExact(memory_key) AS keys, "
        "uniqExact(memory_id) AS ids FROM loom.memory_versions GROUP BY namespace "
        "ORDER BY namespace"
    )
    assert [(k["namespace"], int(k["keys"]), int(k["ids"])) for k in keys] == [
        ("speed-4", 4, 4),
        ("speed-6", 6, 6),
    ]
    # Every version a key has, 1 to 4 of them, not one each.
    assert all(int(k["n"]) > int(k["keys"]) for k in keys)
    # The same key number in two namespaces is two memories.
    (shared,) = ch.rows(
        "SELECT count() AS n FROM (SELECT memory_id FROM loom.memory_versions "
        "GROUP BY memory_id HAVING uniqExact(namespace) > 1)"
    )
    assert int(shared["n"]) == 0
    vectors = ch.rows(
        "SELECT e.version AS version, arrayUniq(e.embedding) AS distinct_values, "
        "e.embedding = e.memory_key_embedding AS same, "
        "length(e.memory_key_embedding) AS key_width, v.head AS head "
        "FROM loom.memory_embeddings AS e JOIN (SELECT namespace, memory_key, max(version) "
        "AS head FROM loom.memory_versions GROUP BY ALL) AS v USING (namespace, memory_key)"
    )
    assert len(vectors) == 10
    for v in vectors:
        # One vector row a key, at the head's version, drawn element by element, and a key
        # vector of its own.
        assert int(v["version"]) == int(v["head"])
        assert int(v["distinct_values"]) > 1000 and not int(v["same"])
        assert int(v["key_width"]) == 3072
    (distinct,) = ch.rows("SELECT uniqExact(embedding) AS n FROM loom.memory_embeddings")
    assert int(distinct["n"]) == 10


@needs_local
def test_statements_end_each_span_on_the_log_s_microsecond_clock(tmp_path: Path) -> None:
    """Two statements of one request that overlap by a fraction of a millisecond are one
    round of the chain; a start row and another op's statement are not counted."""
    ch = _Local(tmp_path / "ch")
    ch.command(
        "CREATE TABLE qlog (type String, event_date Date, log_comment String, "
        "query_start_time_microseconds DateTime64(6), event_time_microseconds DateTime64(6)) "
        "ENGINE = MergeTree ORDER BY tuple()"
    )
    ch.command(
        "INSERT INTO qlog VALUES "
        "('QueryFinish', today(), 'memory.search r1', '2030-01-01 00:00:00.000000', "
        "'2030-01-01 00:00:00.000800'), "
        "('QueryFinish', today(), 'memory.search r1', '2030-01-01 00:00:00.000300', "
        "'2030-01-01 00:00:00.001500'), "
        "('QueryStart', today(), 'memory.search r1', '2030-01-01 00:00:00.000300', "
        "'2030-01-01 00:00:00.000300'), "
        "('QueryFinish', today(), 'memory.get r1', '2030-01-01 00:00:00.002000', "
        "'2030-01-01 00:00:00.002500'), "
        "('QueryFinish', today(), 'memory.search r2', '2030-01-01 00:00:01.000000', "
        "'2030-01-01 00:00:01.000400')"
    )

    spans = statements(ch, "memory.search", ["r1", "r2"], log="qlog")

    assert sorted(spans) == ["r1", "r2"]
    assert len(spans["r1"]) == 2 and serial_depth(spans["r1"]) == 1
    (only,) = spans["r2"]
    assert only[1] - only[0] == pytest.approx(0.0004, abs=1e-6)


def test_statements_flush_the_query_log_alone() -> None:
    sent: list[str] = []
    ch = SimpleNamespace(
        command=sent.append,
        query=lambda sql, parameters: SimpleNamespace(result_rows=[]),
    )
    assert statements(ch, "memory.search", ["r1"]) == {}
    assert sent == ["SYSTEM FLUSH LOGS query_log"]


def test_report_names_the_build_the_paired_difference_and_the_tail() -> None:
    base = Timings(build="aaa", walls=[100.0, 200.0], statements=[17, 18], depths=[14, 15])
    change = Timings(
        build="bbb",
        walls=[90.0, 150.0],
        stages={"embed": [5.0, 7.0], "vector_legs": [50.0, 70.0]},
        statements=[17, 17],
        depths=[12, 13],
    )

    lines = report("memory.search", {"http://a": base, "http://b": change}).splitlines()

    second = lines.index("memory.search at http://b, build bbb, 2 requests")
    assert lines[0] == "memory.search at http://a, build aaa, 2 requests"
    # Two requests are far below what a p99 needs: the tail is the slowest request.
    assert lines[second + 2] == "| | p50 | max |"
    assert lines[second + 4 :] == [
        "| wall ms | 90.0 | 150.0 |",
        "| wall minus the first server's ms | -50.0 | -10.0 |",
        "| statements | 17.0 | 17.0 |",
        "| serial depth | 12.0 | 13.0 |",
        "| stage vector_legs ms | 50.0 | 70.0 |",
        "| stage embed ms | 5.0 | 7.0 |",
    ]


def test_payloads_read_as_a_measurement_reader() -> None:
    args = argparse.Namespace(
        org="o", namespace="n", agent="a", top_k=10, keys=100, extra='{"explain": true}'
    )
    rnd = random.Random(1)

    search = payload("memory.search", args, "alpha beta", rnd)

    assert search == {
        "org": "o",
        "namespace": "n",
        "consumer": CONSUMER,
        "auto_touch": False,
        "agent": "a",
        "query": "alpha beta",
        "top_k": 10,
        "namespace_scope": "this",
        "explain": True,
    }
    get = payload("memory.get", args, "unused", rnd)
    assert get["memory_key"].startswith("k/") and get["consumer"] == CONSUMER
    assert "query" not in get
    pack = payload("context.pack", args, "q", rnd)
    assert pack["query"] == "q" and "top_k" not in pack


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


async def test_the_proxy_delays_a_new_connection_and_each_round_trip() -> None:
    """A first exchange waits the connection time and one round trip; a later exchange on
    the same connection waits the round trip alone."""

    async def echo(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        while data := await reader.read(1024):
            writer.write(data)
            await writer.drain()
        writer.close()

    target = await asyncio.start_server(echo, "127.0.0.1", 0)
    target_port = target.sockets[0].getsockname()[1]
    listen = _free_port()
    proxy = asyncio.create_task(
        search_speed._serve_proxy(listen, f"127.0.0.1:{target_port}", 60.0, 300.0)
    )
    try:
        for _ in range(50):
            try:
                reader, writer = await asyncio.open_connection("127.0.0.1", listen)
                break
            except OSError:
                await asyncio.sleep(0.02)
        took = []
        for message in (b"one", b"two"):
            t0 = time.perf_counter()
            writer.write(message)
            await writer.drain()
            assert await reader.readexactly(len(message)) == message
            took.append(time.perf_counter() - t0)
        writer.close()
    finally:
        proxy.cancel()
        target.close()

    assert took[0] >= 0.36
    assert 0.06 <= took[1] < 0.3

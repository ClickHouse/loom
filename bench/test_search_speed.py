"""Tests for the read-latency harness's own logic — no server, no store, no spend."""

from __future__ import annotations

import argparse
import asyncio
import random
import socket
import time
from typing import Any

import pytest

from bench import search_speed
from bench.search_speed import Timings, _payload, _stage_ms, _statements, report, serial_depth


def test_serial_depth_counts_the_longest_chain_of_statements_one_after_another() -> None:
    assert serial_depth([]) == 0
    # Three statements at once wait for one round of statements.
    assert serial_depth([(0.0, 1.0), (0.1, 1.2), (0.2, 0.9)]) == 1
    # Three after one another, in any order.
    assert serial_depth([(2.0, 3.0), (0.0, 1.0), (1.0, 2.0)]) == 3
    # Two parallel legs, the second of them followed by two more reads.
    assert serial_depth([(0.0, 5.0), (0.0, 1.0), (1.5, 2.0), (2.5, 3.0)]) == 3


def test_stage_ms_reads_the_retrieval_work_clock_or_the_answer_s_own() -> None:
    answer = {"retrieval_work": {"stage_ms": {"embed": 7, "bodies": 25.5, "note": "x"}}}
    assert _stage_ms(answer) == {"embed": 7.0, "bodies": 25.5}
    assert _stage_ms({"stage_ms": {"pack": 30}}) == {"pack": 30.0}
    assert _stage_ms({}) == {}


class _FakeCh:
    def __init__(self, rows: list[tuple[str, float, float]]) -> None:
        self.rows = rows
        self.commands: list[str] = []
        self.queries: list[tuple[str, dict[str, Any]]] = []

    def command(self, sql: str) -> None:
        self.commands.append(sql)

    def query(self, sql: str, parameters: dict[str, Any]) -> Any:
        self.queries.append((sql, parameters))
        return argparse.Namespace(result_rows=self.rows)


def test_statements_flush_the_query_log_and_group_each_request_s_spans() -> None:
    ch = _FakeCh([("r1", 1.0, 1.5), ("r2", 2.0, 2.1), ("r1", 1.5, 1.7)])

    spans = _statements(ch, "memory.search", ["r1", "r2"])

    assert spans == {"r1": [(1.0, 1.5), (1.5, 1.7)], "r2": [(2.0, 2.1)]}
    assert ch.commands == ["SYSTEM FLUSH LOGS query_log"]
    assert ch.queries[0][1] == {"prefix": "memory.search ", "ids": ["r1", "r2"]}


def test_report_lists_wall_statements_depth_and_stages_busiest_first() -> None:
    t = Timings(
        walls=[100.0, 200.0],
        stages={"embed": [5.0, 7.0], "vector_legs": [50.0, 70.0]},
        statements=[17, 18],
        depths=[14, 15],
    )

    lines = report("memory.search", {"http://a": t}).splitlines()

    assert lines[0] == "memory.search at http://a, 2 requests"
    assert lines[4:] == [
        "| wall ms | 100.0 | 200.0 |",
        "| statements | 17.0 | 18.0 |",
        "| serial depth | 14.0 | 15.0 |",
        "| stage vector_legs ms | 50.0 | 70.0 |",
        "| stage embed ms | 5.0 | 7.0 |",
    ]


def test_payloads_name_what_each_op_reads() -> None:
    args = argparse.Namespace(
        org="o", namespace="n", agent="a", top_k=10, keys=100, extra='{"explain": true}'
    )
    rnd = random.Random(1)
    search = _payload("memory.search", args, "alpha beta", rnd)
    assert search == {
        "org": "o",
        "namespace": "n",
        "agent": "a",
        "query": "alpha beta",
        "top_k": 10,
        "explain": True,
    }
    get = _payload("memory.get", args, "unused", rnd)
    assert get["memory_key"].startswith("k/") and "query" not in get
    assert "top_k" not in _payload("context.pack", args, "q", rnd)


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


@pytest.mark.asyncio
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

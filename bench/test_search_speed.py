"""Tests for the read-latency harness's own logic — no server, no spend. The load and the
query-log statements run on clickhouse-local when it is installed."""

from __future__ import annotations

import argparse
import asyncio
import math
import random
import socket
import time
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest

from bench import search_speed
from bench._local_ch import KeptLocalCH
from bench.search_speed import (
    CONSUMER,
    TRAFFIC_CLASS,
    Timings,
    load,
    payload,
    report,
    serial_depth,
    stage_ms,
    statements,
)
from tests.unit import clickhouse_local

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


def _rows(ch: KeptLocalCH, sql: str) -> list[dict[str, Any]]:
    return clickhouse_local.run([], sql, path=ch.path)


@needs_local
def test_load_writes_each_namespace_s_keys_with_vectors_of_their_own(tmp_path: Path) -> None:
    ch = KeptLocalCH(tmp_path / "ch")

    load(argparse.Namespace(sizes="4,6", batch=4), ch=ch, sleep=lambda s: None)

    keys = _rows(
        ch,
        "SELECT namespace, count() AS n, uniqExact(memory_key) AS keys, "
        "uniqExact(memory_id) AS ids FROM loom.memory_versions GROUP BY namespace "
        "ORDER BY namespace",
    )
    assert [(k["namespace"], int(k["keys"]), int(k["ids"])) for k in keys] == [
        ("speed-4", 4, 4),
        ("speed-6", 6, 6),
    ]
    # Every version a key has, 1 to 4 of them, not one each.
    assert all(int(k["n"]) > int(k["keys"]) for k in keys)
    # The same key number in two namespaces is two memories.
    (shared,) = _rows(
        ch,
        "SELECT count() AS n FROM (SELECT memory_id FROM loom.memory_versions "
        "GROUP BY memory_id HAVING uniqExact(namespace) > 1)",
    )
    assert int(shared["n"]) == 0
    vectors = _rows(
        ch,
        "SELECT e.version AS version, arrayUniq(e.embedding) AS distinct_values, "
        "arrayUniq(e.memory_key_embedding) AS distinct_key_values, "
        "e.embedding = e.memory_key_embedding AS same, "
        "length(e.memory_key_embedding) AS key_width, v.head AS head "
        "FROM loom.memory_embeddings AS e JOIN (SELECT namespace, memory_key, max(version) "
        "AS head FROM loom.memory_versions GROUP BY ALL) AS v USING (namespace, memory_key)",
    )
    assert len(vectors) == 10
    for v in vectors:
        # One vector row a key, at the head's version, drawn element by element, and a key
        # vector of its own.
        assert int(v["version"]) == int(v["head"])
        assert int(v["distinct_values"]) > 1000 and not int(v["same"])
        assert int(v["distinct_key_values"]) > 1000 and int(v["key_width"]) == 3072
    (distinct,) = _rows(
        ch,
        "SELECT uniqExact(embedding) AS n, uniqExact(memory_key_embedding) AS keys "
        "FROM loom.memory_embeddings",
    )
    assert (int(distinct["n"]), int(distinct["keys"])) == (10, 10)


@needs_local
def test_load_refuses_a_store_that_holds_another_org_s_memory(tmp_path: Path) -> None:
    ch = KeptLocalCH(tmp_path / "ch")
    ch.command(
        "INSERT INTO loom.memory (org, namespace, agent, memory_key, value) "
        "VALUES ('acme', 'ns', 'a', 'k', 'v')"
    )

    with pytest.raises(SystemExit, match="1 memory rows of other orgs"):
        load(argparse.Namespace(sizes="4", batch=4), ch=ch)

    (written,) = _rows(ch, "SELECT count() AS n FROM loom.memory WHERE org != 'acme'")
    assert int(written["n"]) == 0


def _merging(running: list[int]) -> SimpleNamespace:
    """A client whose `system.merges` reads give `running` in turn; any other read finds no
    row of another org, and every write is taken."""

    def query(sql: str, parameters: dict[str, Any] | None = None) -> SimpleNamespace:
        return SimpleNamespace(result_rows=[[running.pop(0) if "system.merges" in sql else 0]])

    return SimpleNamespace(command=lambda sql, settings=None: None, query=query)


def test_load_returns_once_no_merge_ran_for_five_seconds() -> None:
    # a merge, a gap between two steps, another merge, then five idle readings
    running = [2, 0, 1, 0, 0, 0, 0, 0, 3]
    slept: list[float] = []

    load(argparse.Namespace(sizes="4", batch=4), ch=_merging(running), sleep=slept.append)

    assert slept == [1.0] * 8 and running == [3]


def test_load_fails_after_ten_minutes_of_merges() -> None:
    running = [1] * 601
    slept: list[float] = []

    with pytest.raises(SystemExit, match="still merge after 10 minutes"):
        load(argparse.Namespace(sizes="4", batch=4), ch=_merging(running), sleep=slept.append)

    assert slept == [1.0] * 600 and running == [1]


class _QueryLog(KeptLocalCH):
    """Reads the table `qlog` as `system.query_log` and takes the log flush as done."""

    def command(self, sql: str, settings: dict[str, Any] | None = None) -> None:
        if not sql.startswith("SYSTEM FLUSH LOGS"):
            super().command(sql, settings)

    def query(self, sql: str, parameters: dict[str, Any] | None = None) -> Any:
        return super().query(sql.replace("system.query_log", "qlog"), parameters)


@needs_local
def test_statements_end_each_span_on_the_log_s_microsecond_clock(tmp_path: Path) -> None:
    """Two statements of one request that overlap by a fraction of a millisecond are one
    round of the chain; a start row and another op's statement are not counted, a failed
    statement is."""
    ch = _QueryLog(tmp_path / "ch")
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
        "'2030-01-01 00:00:01.000400'), "
        "('ExceptionWhileProcessing', today(), 'memory.search r3', "
        "'2030-01-01 00:00:02.000000', '2030-01-01 00:00:02.000100'), "
        "('ExceptionBeforeStart', today(), 'memory.search r3', "
        "'2030-01-01 00:00:02.000200', '2030-01-01 00:00:02.000200')"
    )

    spans = statements(ch, "memory.search", ["r1", "r2", "r3"])

    assert sorted(spans) == ["r1", "r2", "r3"]
    # A statement that failed, while running or before it started, was sent all the same.
    assert len(spans["r3"]) == 2
    # The check `measure` runs before its first request: no request ids, no spans.
    assert statements(ch, "memory.search", []) == {}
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
        "",
        # Two differences bound their median on neither side.
        "The paired median's 95% interval: -inf to inf ms.",
    ]


@pytest.mark.parametrize(("n", "tail"), [(200, "max"), (562, "max"), (563, "p99")])
def test_report_shows_the_slowest_request_until_a_p99_is_bounded(n: int, tail: str) -> None:
    walls = [float(i) for i in range(1, n + 1)]
    t = Timings(build="aaa", walls=walls)

    lines = report("memory.search", {"http://a": t}).splitlines()

    assert lines[2] == f"| | p50 | {tail} |"
    high = walls[-1] if tail == "max" else walls[math.ceil(0.99 * n) - 1]
    assert lines[4] == f"| wall ms | {walls[math.ceil(n / 2) - 1]:.1f} | {high:.1f} |"


def test_report_bounds_each_row_by_its_own_count() -> None:
    """600 requests bound the wall's p99; a stage only 300 answers report does not, so its
    row names its count and shows its maximum, and the column says it holds both."""
    walls = [float(i) for i in range(1, 601)]
    some = [float(i) for i in range(1, 301)]
    t = Timings(build="aaa", walls=walls, stages={"chunks": some})

    lines = report("memory.search", {"http://a": t}).splitlines()

    assert lines[2] == "| | p50 | p99 or max |"
    assert lines[4] == f"| wall ms | 300.0 | {walls[math.ceil(0.99 * 600) - 1]:.1f} |"
    assert lines[5] == "| stage chunks ms, 300 requests, max | 150.0 | 300.0 |"


def test_report_lists_the_stages_of_every_server_in_the_first_server_s_order() -> None:
    base = Timings(build="aaa", walls=[1.0], stages={"bodies": [9.0], "vector_legs": [5.0]})
    change = Timings(
        build="bbb",
        walls=[1.0],
        stages={"chunks": [2.0], "vector_legs": [8.0], "bodies": [1.0], "graph": [3.0]},
    )

    lines = report("memory.search", {"http://a": base, "http://b": change}).splitlines()

    stages = [line.split(" ms")[0] for line in lines if line.startswith("| stage ")]
    assert stages == [
        "| stage bodies",
        "| stage vector_legs",
        "| stage bodies",
        "| stage vector_legs",
        "| stage graph",
        "| stage chunks",
    ]


def test_report_lists_stages_whose_first_server_medians_tie_by_name() -> None:
    base = Timings(build="aaa", walls=[1.0], stages={"b": [1.0], "a": [1.0]})
    change = Timings(build="bbb", walls=[1.0], stages={"a": [5.0], "b": [2.0]})

    lines = report("memory.search", {"http://a": base, "http://b": change}).splitlines()

    stages = [line.split(" ms")[0] for line in lines if line.startswith("| stage ")]
    assert stages == ["| stage a", "| stage b", "| stage a", "| stage b"]


def test_report_shows_the_hits_and_names_degraded_and_empty_answers() -> None:
    t = Timings(build="aaa", walls=[1.0, 2.0], hits=[0, 0], degraded=1)

    lines = report("memory.search", {"http://a": t}).splitlines()

    assert "| hits | 0.0 | 0.0 |" in lines
    assert "1 of 2 answers named a degraded reason." in lines
    assert any(line.startswith("No answer held a hit") for line in lines)


def test_report_notes_nothing_when_some_answer_held_a_hit_and_none_was_degraded() -> None:
    t = Timings(build="aaa", walls=[1.0, 2.0], hits=[0, 3], degraded=0)

    lines = report("memory.search", {"http://a": t}).splitlines()

    assert "| hits | 0.0 | 3.0 |" in lines
    assert not any("degraded" in line or line.startswith("No answer") for line in lines)


def test_report_names_a_query_log_that_holds_none_of_the_requests() -> None:
    t = Timings(build="aaa", walls=[10.0], unlogged="localhost:8123")

    lines = report("memory.get", {"http://a": t}).splitlines()

    assert "No statement of these requests is in the query log of localhost:8123." in lines
    assert not any(line.startswith("| statements") for line in lines)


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
        "traffic_class": "interactive",
        "auto_touch": False,
        "agent": "a",
        "query": "alpha beta",
        "top_k": 10,
        "namespace_scope": "this",
        "explain": True,
    }
    get = payload("memory.get", args, "unused", rnd)
    assert get["memory_key"].startswith("k/") and get["consumer"] == CONSUMER
    assert get["traffic_class"] == TRAFFIC_CLASS
    assert "query" not in get
    pack = payload("context.pack", args, "q", rnd)
    assert pack["query"] == "q" and "top_k" not in pack


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


async def _connect(port: int) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
    """A connection to `port` once something listens there, within 5 s."""
    async with asyncio.timeout(5):
        while True:
            try:
                return await asyncio.open_connection("127.0.0.1", port)
            except OSError:
                await asyncio.sleep(0.02)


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
    took = []
    try:
        reader, writer = await _connect(listen)
        try:
            async with asyncio.timeout(5):
                for message in (b"one", b"two"):
                    t0 = time.perf_counter()
                    writer.write(message)
                    await writer.drain()
                    assert await reader.readexactly(len(message)) == message
                    took.append(time.perf_counter() - t0)
        finally:
            writer.close()
    finally:
        proxy.cancel()
        await asyncio.gather(proxy, return_exceptions=True)
        target.close()
        await target.wait_closed()

    assert took[0] >= 0.36
    assert 0.06 <= took[1] < 0.3


async def test_stopping_the_proxy_closes_a_connection_it_holds_open() -> None:
    """A server's keep-alive connection does not keep a stopped proxy running."""

    async def hold(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        await reader.read()
        writer.close()

    target = await asyncio.start_server(hold, "127.0.0.1", 0)
    target_port = target.sockets[0].getsockname()[1]
    listen = _free_port()
    proxy = asyncio.create_task(
        search_speed._serve_proxy(listen, f"127.0.0.1:{target_port}", 0.0, 0.0)
    )
    try:
        reader, writer = await _connect(listen)
        try:
            await asyncio.sleep(0.05)
            proxy.cancel()
            # `wait`, not `timeout`: a cancelled wait for the task would wait for it.
            done, _ = await asyncio.wait({proxy}, timeout=5)
            assert done, "the stopped proxy still holds the connection open"
            assert await asyncio.wait_for(reader.read(), 5) == b""
        finally:
            writer.close()
    finally:
        proxy.cancel()
        await asyncio.gather(proxy, return_exceptions=True)
        target.close()
        await target.wait_closed()


def _serve(monkeypatch: pytest.MonkeyPatch, seen: list[tuple[str, str]]) -> None:
    """Answer each server's requests with its build, a request id `<host>-<n>` and an
    `embed` stage of `n` ms, the `n`th request to that host; record each body sent."""

    def answer(request: httpx.Request) -> httpx.Response:
        host = request.url.host
        if request.url.path == "/v1/health":
            return httpx.Response(200, json={"build_commit": f"build-{host}"})
        seen.append((host, request.read().decode()))
        n = sum(1 for h, _ in seen if h == host)
        stages = {"embed": float(n)}
        return httpx.Response(
            200,
            json={"retrieval_work": {"stage_ms": stages}},
            headers={"x-request-id": f"{host}-{n}"},
        )

    _mock_servers(monkeypatch, answer)


def _mock_servers(
    monkeypatch: pytest.MonkeyPatch, answer: Callable[[httpx.Request], httpx.Response]
) -> None:
    """Every server `measure` calls answers through `answer`."""
    real = httpx.Client
    monkeypatch.setattr(
        search_speed.httpx,
        "Client",
        lambda **kw: real(transport=httpx.MockTransport(answer), **kw),
    )


def _measure_args(env: str) -> argparse.Namespace:
    return argparse.Namespace(
        op="memory.search",
        org="o",
        namespace="n",
        agent="a",
        top_k=10,
        keys=10,
        extra="",
        n=3,
        warm=2,
        seed=7,
        env=env,
        base_url=["http://a", "http://b"],
    )


def test_measure_pairs_each_request_across_the_servers(monkeypatch: pytest.MonkeyPatch) -> None:
    """The warm requests are dropped, every server answers every measured request, and each
    server keeps its own build, request ids and stage clocks in request order."""
    seen: list[tuple[str, str]] = []
    _serve(monkeypatch, seen)

    out = search_speed._measure(_measure_args(env=""))

    assert [t.build for t in out.values()] == ["build-a", "build-b"]
    # Five requests each, the first two warm: the same five bodies reached both servers.
    assert [b for h, b in seen if h == "a"] == [b for h, b in seen if h == "b"]
    assert len(seen) == 10
    for host, t in zip("ab", out.values(), strict=True):
        assert t.request_ids == [f"{host}-3", f"{host}-4", f"{host}-5"]
        assert t.stages == {"embed": [3.0, 4.0, 5.0]}
        assert len(t.walls) == 3 and not t.statements
        # the answers list no `results`, so no hit is counted
        assert t.hits == [] and t.degraded == 0


def test_measure_counts_each_answer_s_hits_and_the_degraded_answers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def answer(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/health":
            return httpx.Response(200, json={"build_commit": "x"})
        cut = request.url.host == "b"
        read = {"results": [] if cut else [{}, {}], "degraded": ["fact: timeout"] if cut else []}
        return httpx.Response(200, json=read, headers={"x-request-id": "r"})

    _mock_servers(monkeypatch, answer)

    a, b = search_speed._measure(_measure_args(env="")).values()

    assert (a.hits, a.degraded) == ([2, 2, 2], 0)
    assert (b.hits, b.degraded) == ([0, 0, 0], 3)


def test_measure_keeps_the_traffic_class_each_server_put_the_requests_in(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A server whose namespace row or token outranks the request's class answers with
    another; one that names none reads as ''."""
    classes = {"a": "interactive;source=hint", "b": "bench;source=namespace", "c": ""}

    def answer(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/health":
            return httpx.Response(200, json={"build_commit": "x"})
        named = classes[request.url.host]
        headers = {"x-request-id": "r"} | ({"x-loom-traffic-class": named} if named else {})
        return httpx.Response(200, json={}, headers=headers)

    _mock_servers(monkeypatch, answer)
    args = _measure_args(env="")
    args.base_url = ["http://a", "http://b", "http://c"]

    a, b, c = search_speed._measure(args).values()

    assert (a.classes, b.classes, c.classes) == ({"interactive"}, {"bench"}, {""})


def test_report_names_a_traffic_class_other_than_an_agent_call_s() -> None:
    base = Timings(build="aaa", walls=[1.0], classes={"interactive"})
    change = Timings(build="bbb", walls=[1.0], classes={"bench", ""})

    lines = report("memory.search", {"http://a": base, "http://b": change}).splitlines()

    named = [line for line in lines if "traffic classes" in line]
    assert named == ["The server put these requests in the traffic classes: bench, none named."]


def test_measure_refuses_a_base_url_named_twice(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[tuple[str, str]] = []
    _serve(monkeypatch, seen)
    args = _measure_args(env="")
    args.base_url = ["http://a", "http://a"]

    with pytest.raises(SystemExit, match="once"):
        search_speed._measure(args)
    assert seen == []


def test_a_refused_request_stops_the_run_with_the_server_s_reason(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A server that refuses a request stops the run on that request, and the error carries
    the reason the server gave; nothing is resent."""
    sent: list[str] = []

    def answer(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/health":
            return httpx.Response(200, json={"build_commit": "b"})
        sent.append(request.url.host)
        return httpx.Response(422, json={"detail": {"code": "unknown_field"}})

    _mock_servers(monkeypatch, answer)

    with pytest.raises(httpx.HTTPStatusError, match="unknown_field"):
        search_speed._measure(_measure_args(env=""))
    assert len(sent) == 1


def test_measure_counts_each_request_s_statements_from_the_query_log(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A request with no statement in the log counts 0; a server none of whose requests is
    in the log is named as unlogged, with the host and port the env names."""
    _serve(monkeypatch, [])
    logged = {
        "a-3": [(0.0, 1.0), (0.5, 1.5), (2.0, 3.0)],
        "a-5": [(0.0, 1.0)],
    }

    def query(sql: str, parameters: dict[str, Any]) -> SimpleNamespace:
        rows = [(r, s, e) for r in parameters["ids"] for s, e in logged.get(r, [])]
        return SimpleNamespace(result_rows=rows)

    ch = SimpleNamespace(command=lambda sql: None, query=query)
    monkeypatch.setattr(
        search_speed, "harness_env", lambda path: {"LOOM_CH_HOST": "h", "LOOM_CH_PORT": "9"}
    )
    monkeypatch.setattr(search_speed, "ch_client", lambda env: ch)

    a, b = search_speed._measure(_measure_args(env="x")).values()

    assert (a.statements, a.depths, a.unlogged) == ([3, 0, 1], [2, 0, 1], "")
    assert (b.statements, b.depths, b.unlogged) == ([], [], "h:9")


@pytest.mark.parametrize("fails", ["connect", "flush", "read"])
def test_measure_checks_the_query_log_before_the_first_request(
    monkeypatch: pytest.MonkeyPatch, fails: str
) -> None:
    """A query log's ClickHouse that cannot be reached, or a log that cannot be flushed or
    read, stops the run before any request is sent."""
    seen: list[tuple[str, str]] = []
    _serve(monkeypatch, seen)

    def refuse(*_args: Any, **_kw: Any) -> Any:
        raise PermissionError(fails)

    def no_rows(sql: str, parameters: dict[str, Any]) -> SimpleNamespace:
        return SimpleNamespace(result_rows=[])

    ch = SimpleNamespace(
        command=refuse if fails == "flush" else lambda sql: None,
        query=refuse if fails == "read" else no_rows,
    )
    monkeypatch.setattr(search_speed, "harness_env", lambda path: {"LOOM_CH_HOST": "h"})
    monkeypatch.setattr(search_speed, "ch_client", refuse if fails == "connect" else lambda env: ch)

    with pytest.raises(PermissionError):
        search_speed._measure(_measure_args(env="x"))
    assert seen == []


def test_measure_shuffles_which_server_answers_first(monkeypatch: pytest.MonkeyPatch) -> None:
    """Each request goes to the servers in an order of its own, so neither server always
    answers first, on a warm cache or after the other's statements."""
    seen: list[tuple[str, str]] = []
    _serve(monkeypatch, seen)
    args = _measure_args(env="")
    args.n, args.warm = 20, 0

    search_speed._measure(args)

    firsts = [host for host, _ in seen[::2]]
    assert len(firsts) == 20 and set(firsts) == {"a", "b"}
    # The two servers of each request got the same body.
    assert all(a[1] == b[1] for a, b in zip(seen[::2], seen[1::2], strict=True))

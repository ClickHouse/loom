"""Rung L's clickhouse_only section (`bench/content_scale_clickhouse_only.py`): the analyzer
corpus's shapes against tests/analyzer/shapes.txt on the ClickHouse-only stack, and each op's
read statements a call of the fixed workload beside the committed baseline's, as the gate
reads them. A run refuses a stack that is not fresh."""

from __future__ import annotations

import functools
import json
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import httpx
import pytest

from bench import content_scale_clickhouse_only as co
from bench import content_scale_gates as gates
from tests.analyzer import corpus
from tests.unit import clickhouse_local

COMMITTED = corpus.read_shapes()


def _shape(s: str) -> corpus.Shape:
    return corpus.Shape(s, f"SELECT {s}", f"SELECT '{s}'", {})


def _rendered(shapes: Sequence[str]) -> dict[str, corpus.Shape]:
    return {s: _shape(s) for s in shapes}


@pytest.fixture
def analyzer(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """A migrated ClickHouse whose analyzer accepts every shape but those the list names."""
    rejected: list[str] = []

    def check(shapes: dict[str, corpus.Shape], client: Any) -> list[corpus.Verdict]:
        return [corpus.Verdict(s, "select", s not in rejected) for s in sorted(shapes)]

    monkeypatch.setattr(corpus, "pending_migrations", lambda client: ())
    monkeypatch.setattr(corpus, "check", check)
    return rejected


def test_a_shape_missing_from_shapes_txt_fails_the_shapes(analyzer: list[str]) -> None:
    assert COMMITTED, "tests/analyzer/shapes.txt holds no shape"
    assert co.shapes_verdict(_rendered([*COMMITTED, "0123456789ab"]), COMMITTED, None) == "fail"
    # One the file holds that no builder renders fails too; the file's own set passes.
    assert co.shapes_verdict(_rendered(list(COMMITTED)[1:]), COMMITTED, None) == "fail"
    assert co.shapes_verdict(_rendered(list(COMMITTED)), COMMITTED, None) == "pass"


def test_a_shape_the_analyzer_rejects_fails_the_shapes(analyzer: list[str]) -> None:
    analyzer.append(next(iter(COMMITTED)))
    assert co.shapes_verdict(_rendered(list(COMMITTED)), COMMITTED, None) == "fail"


def test_a_stack_short_of_a_migration_fails_the_shapes(
    analyzer: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(corpus, "pending_migrations", lambda client: ("0999_later.sql",))
    assert co.shapes_verdict(_rendered(list(COMMITTED)), COMMITTED, None) == "fail"


def test_the_reads_are_the_baselines_then_the_runs_and_the_gate_holds_them_equal() -> None:
    before = {"memory.get": 40, "memory.set": 100}
    after = {"memory.get": 40, "memory.set": 120, "memory.search": 7}
    found = co.section("pass", before, after)
    assert found == {
        "shapes": "pass",
        "reads": {"memory.get": [40, 40], "memory.search": [None, 7], "memory.set": [100, 120]},
    }
    judged = gates.clickhouse_only({"clickhouse_only": found}, gates.Model())
    failed = [c.name for c in judged.checks if c.verdict == "fail"]
    assert failed == ["reads of memory.search", "reads of memory.set"]
    same = co.section("pass", before, before)
    assert gates.clickhouse_only({"clickhouse_only": same}, gates.Model()).verdict == "pass"
    shapes_failed = co.section("fail", before, before)
    assert gates.clickhouse_only({"clickhouse_only": shapes_failed}, gates.Model()).verdict == (
        "fail"
    )


def test_an_ops_reads_are_its_calls_median_and_a_call_with_no_read_counts_zero() -> None:
    calls = [(op, f"{op}-{i}") for op in co.WORKLOAD for i in range(co.CALLS)]
    found = {f"memory.set-{i}": 4 for i in range(co.CALLS)}
    found["memory.set-0"] = 9  # the first call filled a cache
    found |= {f"memory.get-{i}": 2 for i in range(co.CALLS // 2 + 1)}
    assert co.reads_a_call(calls, found) == {
        "memory.set": 4,
        "memory.get": 2,
        "memory.search": 0,
        "memory.delete": 0,
    }


@pytest.mark.skipif(clickhouse_local.CLICKHOUSE is None, reason="clickhouse binary not installed")
def test_a_request_reads_its_selects_and_each_lock_statement_once() -> None:
    def row(
        request: str, table: str, shape: int, type_: str = "QueryFinish", kind: str = "Select"
    ) -> str:
        return (
            f"('{type_}', today(), 1, '{kind}', ['loom'], ['loom.{table}'], "
            f"'SELECT v FROM loom.{table}', 'memory.set {request} t', {shape})"
        )

    polls = [row("r1", "_migration_lock", 10)] * 5  # one lease polled as long as it waits
    rows = [
        row("r1", "memory", 1),
        row("r1", "memory", 2),
        *polls,
        row("r1", "_migration_lock", 11),
        row("r1", "memory", 3, type_="QueryStart"),
        row("r1", "memory", 4, kind="Insert"),
        row("r2", "memory", 1),
        row("r3", "_migration_lock", 10),  # a lock read on an op that took none
    ]
    setup = [
        "USE loom",
        "CREATE TABLE query_log (type String, event_date Date, is_initial_query UInt8, "
        "query_kind String, databases Array(String), tables Array(String), query String, "
        "log_comment String, normalized_query_hash UInt64) ENGINE = Memory",
        "INSERT INTO query_log VALUES " + ", ".join(rows),
    ]
    sql = co.READS.replace("system.query_log", "query_log")

    found = clickhouse_local.run(setup, sql, {"ids": ["r1", "r2", "r3"]})

    assert {r["request"]: int(r["reads"]) for r in found} == {"r1": 4, "r2": 1, "r3": 1}


class Stack:
    """A ClickHouse-only server and its ClickHouse: each call answers 200 under a request id
    of its own, and the query log holds `reads` read statements for each request of an op.
    `used` is what the fresh-stack check finds before the run."""

    def __init__(self, authority: str = "clickhouse") -> None:
        self.authority = authority
        self.sent: list[tuple[str, dict[str, Any]]] = []
        self.reads = {"memory.set": 10, "memory.get": 3, "memory.search": 25}
        self.used = 0
        self.flushed = False

    def __call__(self, request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/health":
            return httpx.Response(200, json={"storage_authority": self.authority})
        op = request.url.path.removeprefix("/v1/")
        self.sent.append((op, json.loads(request.content)))
        return httpx.Response(200, json={}, headers={"X-Request-Id": f"r{len(self.sent)}"})

    # The ClickHouse client's side.
    def command(self, sql: str) -> int | None:
        if sql == co.USED:
            assert self.flushed
            return self.used
        self.flushed = sql == "SYSTEM FLUSH LOGS query_log"
        return None

    def query(self, sql: str, parameters: dict[str, Any]) -> Any:
        assert self.flushed and sql == co.READS
        assert parameters["ids"] == [f"r{n}" for n in range(1, len(self.sent) + 1)]
        rows = [
            {"request": f"r{n}", "reads": self.reads[op]}
            for n, (op, _) in enumerate(self.sent, 1)
            if op in self.reads
        ]
        return type("Result", (), {"named_results": lambda _: rows})()


@pytest.fixture
def stack(monkeypatch: pytest.MonkeyPatch, analyzer: list[str]) -> Stack:
    found = Stack()

    async def render_all() -> tuple[list[Any], dict[str, corpus.Shape]]:
        return [], _rendered(list(COMMITTED))

    client = functools.partial(httpx.Client, transport=httpx.MockTransport(found))
    monkeypatch.setattr(httpx, "Client", client)
    monkeypatch.setattr(corpus, "ch_client", lambda: found)
    monkeypatch.setattr(corpus, "render_all", render_all)
    monkeypatch.setenv("LOOM_BASE_URL", "http://loom.test")
    monkeypatch.setenv("LOOM_API_KEY", "key")
    monkeypatch.setenv("LOOM_CH_HOST", "clickhouse.test")
    return found


def test_a_run_against_its_own_baseline_passes_the_gate(stack: Stack, tmp_path: Path) -> None:
    baseline, out = tmp_path / "reads.json", tmp_path / "clickhouse_only.json"
    assert co.main(["--org", "o", "--record", str(baseline)]) == 0
    assert json.loads(baseline.read_text()) == {
        "memory.set": 10,
        "memory.get": 3,
        "memory.search": 25,
        "memory.delete": 0,
    }
    # Each op in order, each call with the same body on every run.
    assert [op for op, _ in stack.sent] == [op for op in co.WORKLOAD for _ in range(co.CALLS)]
    assert stack.sent[0][1] == co.body("memory.set", "o", "clickhouse-only", 0)
    assert stack.sent[0][1]["memory_key"] == "clickhouse-only-0"
    first = stack.sent[:]

    stack.sent.clear()
    assert co.main(["--org", "o", "--out", str(out), "--baseline", str(baseline)]) == 0
    assert stack.sent == first
    found = json.loads(out.read_text())
    assert found["shapes"] == "pass"
    assert found["reads"]["memory.search"] == [25, 25]
    assert gates.clickhouse_only({"clickhouse_only": found}, gates.Model()).verdict == "pass"

    stack.reads["memory.get"] = 4  # a change that added a read
    stack.sent.clear()
    assert co.main(["--org", "o", "--out", str(out), "--baseline", str(baseline)]) == 0
    moved = json.loads(out.read_text())
    assert moved["reads"]["memory.get"] == [3, 4]
    assert gates.clickhouse_only({"clickhouse_only": moved}, gates.Model()).verdict == "fail"


def test_the_section_needs_a_baseline_and_a_clickhouse_only_server(
    stack: Stack, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    out = tmp_path / "clickhouse_only.json"
    missing = tmp_path / "none.json"
    assert co.main(["--org", "o", "--out", str(out), "--baseline", str(missing)]) == co.REFUSED
    assert stack.sent == [] and not out.exists()
    stack.authority = "postgres"
    assert co.main(["--org", "o", "--record", str(tmp_path / "r.json")]) == co.REFUSED
    assert stack.sent == []
    stack.authority = "clickhouse"
    for name in ("LOOM_BASE_URL", "LOOM_API_KEY", "LOOM_CH_HOST"):
        with monkeypatch.context() as unset:
            unset.delenv(name)
            assert co.main(["--org", "o", "--record", str(tmp_path / "r.json")]) == co.REFUSED
    assert stack.sent == [] and not (tmp_path / "r.json").exists()


@pytest.mark.parametrize("out", ["--record", "--out"])
def test_a_stack_that_served_memory_requests_or_holds_memories_is_refused(
    stack: Stack, tmp_path: Path, out: str
) -> None:
    baseline = tmp_path / "reads.json"
    baseline.write_text(json.dumps(dict.fromkeys(co.WORKLOAD, 1)))
    found = tmp_path / "found.json"
    stack.used = 1  # an earlier run's request, or a memory
    argv = ["--org", "o", out, str(found), "--baseline", str(baseline)]
    assert co.main(argv) == co.REFUSED
    assert stack.sent == [] and not found.exists()

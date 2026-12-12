"""The web CPU release check's verdict and /proc readers, on synthetic samples and a
fake /proc: no server."""

from __future__ import annotations

import asyncio
import os
import random
from collections import Counter
from pathlib import Path

import httpx
import pytest

from bench import web_cpu_per_op as cpu
from scripts.ops.benchmark import percentile

TICK = os.sysconf("SC_CLK_TCK")


def _stat(proc: Path, pid: int, ppid: int, utime: int, stime: int, name: str = "python") -> None:
    # Fields 3 to 15 of proc(5)'s stat: state, ppid, ..., utime, stime; the name may
    # hold spaces and parentheses.
    after = ["S", str(ppid), *["0"] * 9, str(utime), str(stime), "7", "9"]
    (proc / str(pid)).mkdir(parents=True)
    (proc / str(pid) / "stat").write_text(f"{pid} ({name}) " + " ".join(after) + "\n")


def _samples(p99: float) -> list[float]:
    """A hundred calls whose p99 is `p99`: the rest well under every budget."""
    return [5.0] * 98 + [p99, p99 + 40]


def _inside() -> dict[str, float]:
    return {op: percentile(_samples(budget - 0.5), 0.99) for op, budget in cpu.BUDGETS_MS.items()}


def test_a_run_inside_every_budget_passes() -> None:
    assert cpu.failures(_inside(), 0.96) == []


@pytest.mark.parametrize("op", sorted(cpu.BUDGETS_MS))
def test_a_p99_past_its_budget_fails_that_op(op: str) -> None:
    p99 = _inside()
    p99[op] = percentile(_samples(cpu.BUDGETS_MS[op] + 0.5), 0.99)
    found = cpu.failures(p99, 1.0)
    assert len(found) == 1 and found[0].startswith(f"{op}: main-thread CPU p99")


def test_the_budgets_are_search_50_get_12_and_each_set_60_ms() -> None:
    assert cpu.BUDGETS_MS == {"get": 12.0, "set_new": 60.0, "set_rev": 60.0, "search": 50.0}


def test_an_exponent_of_0_9_fails_and_linear_scaling_passes() -> None:
    sublinear = cpu.scaling_exponent({p: 20.0 * p**0.9 for p in cpu.PROCESSES})
    assert sublinear == pytest.approx(0.9)
    assert cpu.failures(_inside(), sublinear) == ["throughput exponent 0.900 is below 0.95"]
    linear = cpu.scaling_exponent({1: 20.0, 2: 40.0, 4: 80.0})
    assert linear == pytest.approx(1.0) and cpu.failures(_inside(), linear) == []


def test_the_proc_reader_sums_utime_and_stime_of_the_given_pids(tmp_path: Path) -> None:
    _stat(tmp_path, 10, 1, utime=300, stime=100, name="python -m x (web)")
    _stat(tmp_path, 11, 10, utime=50, stime=25)
    _stat(tmp_path, 12, 1, utime=9000, stime=9000)
    assert cpu.proc_cpu_s([10, 11], tmp_path) == pytest.approx(475 / TICK)
    # A process that exited between two readings counts nothing.
    assert cpu.proc_cpu_s([10, 11, 99], tmp_path) == pytest.approx(475 / TICK)


def test_busy_time_subtracts_the_idle_baseline() -> None:
    # 2.5 CPU seconds over 10 wall seconds, of which 0.02 cores is idle work.
    assert cpu.busy_s(4.0, 6.5, idle_rate=0.02, wall_s=10.0) == pytest.approx(2.3)
    assert cpu.busy_s(4.0, 4.0, idle_rate=0.0, wall_s=10.0) == 0.0


def test_the_main_thread_reader_reads_schedstat_nanoseconds(tmp_path: Path) -> None:
    task = tmp_path / "10" / "task" / "10"
    task.mkdir(parents=True)
    (task / "schedstat").write_text("12500000 400000 77\n")
    assert cpu.thread_cpu_s(10, tmp_path) == pytest.approx(0.0125)


def test_descendants_walk_the_whole_tree(tmp_path: Path) -> None:
    _stat(tmp_path, 10, 1, 0, 0)
    _stat(tmp_path, 11, 10, 0, 0)
    _stat(tmp_path, 12, 10, 0, 0)
    _stat(tmp_path, 13, 12, 0, 0)
    _stat(tmp_path, 14, 1, 0, 0)
    (tmp_path / "self").mkdir()
    assert cpu.descendants(10, tmp_path) == [10, 11, 12, 13]
    assert cpu.descendants(14, tmp_path) == [14]


def test_a_measured_call_not_answered_200_is_named() -> None:
    report = {
        "per_op": {"get": {"codes": {"200": 300}}, "search": {"codes": {"200": 298, "429": 2}}},
        "throughput": {1: {"codes": {"200": 40}}, 4: {"codes": {"200": 90, "ReadTimeout": 1}}},
    }
    assert cpu.unanswered(report) == ["search: 429 x2", "mix at 4: ReadTimeout x1"]


def test_every_call_names_the_whole_scope() -> None:
    calls = cpu.Calls("org1", ["ns-a", "ns-b"], seed_keys=5, rng=random.Random(1))
    scope = {"org", "namespace", "agent", "user_id"}
    for name in cpu.BUDGETS_MS:
        path, body = calls.op(name)
        assert scope <= body.keys() and body["org"] == "org1"
        assert body["namespace"] in ("ns-a", "ns-b")
    assert calls.op("get")[1]["memory_key"] in calls.keys
    assert calls.op("set_rev")[1]["memory_key"] in calls.keys
    assert calls.op("set_new")[1]["memory_key"].startswith("new/")
    assert calls.op("search")[0] == "/v1/memory.search"
    path, body = calls.seed("ns-a", 0, 5)
    assert path == "/v1/memory.bulk_set"
    assert [e["memory_key"] for e in body["entries"]] == calls.keys


def test_a_refusal_is_counted_with_its_error_code() -> None:
    def answer(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/memory.get":
            return httpx.Response(200, json={})
        if request.url.path == "/v1/memory.set":
            return httpx.Response(429, json={"detail": {"code": "RATE_LIMITED"}})
        raise httpx.ConnectError("refused", request=request)

    async def send_three() -> Counter[str]:
        codes: Counter[str] = Counter()
        transport = httpx.MockTransport(answer)
        async with httpx.AsyncClient(base_url="http://loom", transport=transport) as c:
            for path in ("/v1/memory.get", "/v1/memory.set", "/v1/memory.search"):
                await cpu._send(c, (path, {}), codes)
        return codes

    assert asyncio.run(send_three()) == {"200": 1, "429:RATE_LIMITED": 1, "ConnectError": 1}

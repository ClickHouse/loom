"""The two statements ops.incidents reads, on clickhouse-local over the production tables:
the failure streaks of this deployment's enabled workers, and the org's calls per SLO
class that failed on the server."""

from __future__ import annotations

import pytest

from server.insights.store import ops as ops_store
from server.workers import status_store
from tests.unit.clickhouse_local import CLICKHOUSE, LocalCH, ddl

pytestmark = pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")

_ENABLED = ["a", "b", "d", "e", "f", "g", "h"]

# (worker, label, minutes ago, consecutive failures, error class, version)
_PASSES = [
    ("a", "deploy:api", 60, 3, "ConnectionError", 1),
    ("a", "iso:x", 50, 5, "TimeoutError", 1),  # an isolated server's row
    ("b", "", 420, 4, "ConnectionError", 1),  # older than the 6 h window
    ("c", "deploy:api", 60, 9, "ConnectionError", 1),  # not an enabled worker
    ("d", "deploy:api", 61, 3, "ConnectionError", 1),
    ("d", "deploy:api", 61, 0, "", 2),  # a later version cleared the streak
    ("e", "deploy:api", 120, 4, "ConnectionError", 1),
    ("e", "deploy:workers:green", 30, 0, "", 1),  # its freshest pass succeeded
    ("f", "", 90, 3, "OSError", 1),  # an unlabelled deployment process
    ("g", "deployer:x", 40, 6, "ConnectionError", 1),  # `deploy` is not its first segment
    ("h", "deploy:api", 20, 2, "ConnectionError", 1),  # under the threshold
]


def _worker_rows() -> str:
    values = ", ".join(
        f"('{w}', '{label}', {ago}, {streak}, '{kind}', {version})"
        for w, label, ago, streak, kind, version in _PASSES
    )
    return (
        "INSERT INTO loom.worker_status (pass_id, worker, instance_label, pass_started, "
        "pass_finished, status, error_class, consecutive_failures, version) "
        "SELECT generateUUIDv4(), w, l, now64(3) - toIntervalMinute(m), "
        "now64(3) - toIntervalMinute(m) + toIntervalSecond(1), if(f > 0, 'error', 'ok'), k, f, v "
        "FROM values('w String, l String, m UInt32, f UInt16, k String, v UInt64', "
        f"{values})"
    )


async def _streaks(label: str) -> list[tuple[str, int, str]]:
    ch = LocalCH(ddl("worker_status"), _worker_rows())
    rows = await status_store.failing_streaks(_ENABLED, label, 3, 6, ch=ch)
    return [(r["worker"], int(r["consecutive_failures"]), r["error_class"]) for r in rows]


async def test_the_deployment_reads_its_enabled_workers_current_streaks() -> None:
    assert await _streaks("deploy:api") == [("a", 3, "ConnectionError"), ("f", 3, "OSError")]
    assert await _streaks("") == [("a", 3, "ConnectionError"), ("f", 3, "OSError")]


async def test_another_server_reads_only_its_own_label() -> None:
    assert await _streaks("iso:x") == [("a", 5, "TimeoutError")]
    assert await _streaks("deployer:x") == [("g", 6, "ConnectionError")]


def test_a_deployment_label_has_deploy_as_its_first_segment() -> None:
    assert status_store.is_deployment_label("")
    assert status_store.is_deployment_label("deploy:workers:green")
    assert not status_store.is_deployment_label("deployer:x")
    assert not status_store.is_deployment_label("iso:x")


# (minutes ago, SLO class, org, operation, requests, server errors)
_CALLS = [
    (3, "interactive", "o1", "code.search", 1600, 1600),
    (2, "interactive", "o1", "code.grep", 18, 18),
    (3, "interactive", "o2", "code.search", 50, 0),  # another org's
    (3, "", "o1", "code.search", 7, 7),  # a resume mark of the rollup
    (40, "batch", "o1", "code.search", 30, 30),  # outside the window
    (2, "read", "o1", "memory.get", 100, 15),
    (2, "read", "o1", "ops.incidents", 180, 0),  # a client's polls: not in the share
    (2, "read", "o3", "memory.get", 10, 10),
    (2, "read", "o3", "ops.incidents", 30, 0),  # nor toward the call floor
]


def _sli_rows() -> str:
    values = ", ".join(
        f"({ago}, '{cls}', '{org}', '{op}', {n}, {failed})"
        for ago, cls, org, op, n, failed in _CALLS
    )
    return (
        "INSERT INTO loom_telemetry.sli_minute (minute, slo_class, operation, transport, "
        "traffic_class, org, requests, server_errors) "
        "SELECT toStartOfMinute(now() - toIntervalMinute(m)), c, op, 'mcp', 'agent', o, r, e "
        "FROM values('m UInt32, c String, o String, op String, r UInt64, e UInt64', "
        f"{values})"
    )


async def test_the_request_read_sums_the_orgs_classes_in_the_window() -> None:
    ch = LocalCH(
        "CREATE DATABASE IF NOT EXISTS loom_telemetry",
        ddl("sli_minute", "loom_telemetry"),
        _sli_rows(),
    )

    async def read(org: str) -> list[tuple[str, int, int]]:
        rows = await ops_store.request_errors_by_class(org, 15, ch=ch)  # type: ignore[arg-type]
        return [(r["slo_class"], int(r["requests"]), int(r["server_errors"])) for r in rows]

    assert await read("o1") == [("interactive", 1618, 1618), ("read", 100, 15)]
    assert await read("o2") == [("interactive", 50, 0)]
    assert await read("o3") == [("read", 10, 10)]
    assert await read("o4") == []

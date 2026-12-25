"""Negative controls for the private code recovery drill."""

from __future__ import annotations

import sys
from unittest.mock import Mock

import httpx
import pytest

from scripts.gates import code_recovery as gate


@pytest.mark.parametrize("samples", ["0", "31"])
def test_unbounded_samples_stop_before_starting_a_container(samples, monkeypatch):
    container = Mock()
    monkeypatch.setattr(gate, "clickhouse", container)
    monkeypatch.setattr(sys, "argv", ["code_recovery", "--samples", samples])
    with pytest.raises(SystemExit) as exc:
        gate.main()
    assert exc.value.code == 2
    container.assert_not_called()


@pytest.mark.parametrize(
    "change",
    [{"causes": []}, {"epistemic": "exact"}, {"edges": [{"path": "src/probe.py"}]}],
)
def test_the_delayed_read_must_show_the_backlog_and_no_edges(change):
    server = Mock()
    server.call.return_value = {
        "causes": ["repair_pending"],
        "epistemic": "lower_bound",
        "edges": [],
    } | change
    with pytest.raises(AssertionError):
        gate.graph(server, "reader", pending=True, lagging=True)


def test_an_unreadable_repair_queue_cannot_count_as_a_successful_drain():
    server = Mock()
    server.call.return_value = {
        "causes": ["repair_state_unread"],
        "edges": [{"path": "src/probe.py", "from_symbol": "probe::run"}],
    }
    with pytest.raises(AssertionError):
        gate.graph(server, "reader", pending=False)


def test_a_failed_lag_check_releases_the_replica_and_returns_the_original_table(monkeypatch):
    exchange = "EXCHANGE TABLES loom.code_edges AND loom.reader"
    swapped = paused = False

    def sql(port, query, **kwargs):
        nonlocal swapped, paused
        if query == exchange:
            swapped = not swapped
        if query == "SYSTEM STOP REPLICATION QUEUES loom.code_edges":
            paused = True
        if query == "SYSTEM START REPLICATION QUEUES loom.code_edges":
            paused = False
        return "1"

    def fail(*args):
        assert swapped and paused
        raise RuntimeError("failed read")

    server = Mock(ch_port=123)
    server.call.side_effect = fail
    monkeypatch.setattr(gate, "sql", sql)
    with pytest.raises(RuntimeError, match="failed read"):
        gate.replica_lag(server, "reader")
    assert not swapped and not paused


@pytest.mark.parametrize(
    "busy,code,message",
    [
        (False, "RATE_LIMITED", "org already has 1 requests running"),
        (True, "SERVER_BUSY", "org already has 1 requests running"),
        (True, "RATE_LIMITED", "other quota"),
        (True, "RATE_LIMITED", "org already has 2 requests running"),
        (True, "RATE_LIMITED", "org already has 1 requests running at src/probe.py"),
    ],
)
async def test_only_busy_org_slot_refusals_without_paths_are_accepted(busy, code, message):
    def refuse(request):
        return httpx.Response(
            429, headers={"Retry-After": "1"}, json={"detail": {"code": code, "message": message}}
        )

    async with httpx.AsyncClient(
        base_url="http://test", transport=httpx.MockTransport(refuse)
    ) as client:
        with pytest.raises(AssertionError if busy else httpx.HTTPStatusError):
            await gate.timed(client, gate.CALLERS if busy else gate.NEIGHBOR, "reader", busy=busy)


async def test_a_successful_read_from_the_wrong_org_fails_the_drill():
    def wrong_caller(request):
        edge = {
            "path": "src/probe.py",
            "line": 3,
            "from_symbol": "probe::run",
            "to_symbol": "probe::double",
        }
        return httpx.Response(200, json={"edges": [edge]})

    async with httpx.AsyncClient(
        base_url="http://test", transport=httpx.MockTransport(wrong_caller)
    ) as client:
        with pytest.raises(AssertionError):
            await gate.timed(client, gate.NEIGHBOR, "reader")

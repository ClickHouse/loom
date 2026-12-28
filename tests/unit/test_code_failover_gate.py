"""Failure boundaries for the two-node code read drill."""

from __future__ import annotations

import json
import sys
from types import SimpleNamespace
from unittest.mock import Mock

import httpx
import pytest

from scripts.gates import code_failover as gate

PRIMARY = SimpleNamespace(name="private-primary", url="http://primary")
STANDBY = SimpleNamespace(name="private-standby", url="http://standby")
EDGE = {
    "path": "src/probe.py",
    "line": 3,
    "from_symbol": "src.probe::run",
    "to_symbol": "src.probe::double",
    "confidence": 1.0,
}
ANSWER = {
    "seed_symbols": ["src.probe::double"],
    "epistemic": "lower_bound",
    "causes": ["treesitter_only_files"],
    "edges": [EDGE],
}


@pytest.fixture(autouse=True)
def tokens(monkeypatch):
    monkeypatch.setattr(gate, "mint", lambda *a, **kw: "private-token")


@pytest.mark.parametrize("samples", ["0", "21"])
def test_out_of_bounds_reads_never_start_containers(monkeypatch, samples):
    pair = Mock()
    monkeypatch.setattr(gate, "pair", pair)
    monkeypatch.setattr(sys, "argv", ["code_failover", "--samples", samples])
    with pytest.raises(SystemExit):
        gate.main()
    pair.assert_not_called()


@pytest.mark.parametrize(
    "change",
    [
        {"causes": ["repair_pending"]},
        {"causes": ["repair_state_unread"]},
        {"epistemic": "exact"},
        {"seed_symbols": []},
        {"edges": [EDGE]},
    ],
)
def test_unmarked_lag_requires_the_known_seed_and_an_empty_lower_bound(change):
    def serve(request):
        return httpx.Response(200, json=ANSWER | {"edges": []} | change)

    with httpx.Client(transport=httpx.MockTransport(serve)) as client:
        reads = gate.Reads(client, 1)
        with pytest.raises(AssertionError):
            reads.request(STANDBY, "lag")


def test_recovery_rejects_a_stale_edge_at_the_same_site():
    with httpx.Client(
        transport=httpx.MockTransport(lambda _: httpx.Response(200, json=ANSWER))
    ) as client:
        reads = gate.Reads(client, 1)
        reads.confidence = 0.875
        with pytest.raises(AssertionError):
            reads.sample(PRIMARY, "rejoined")


@pytest.mark.parametrize("status", [401, 429, 503])
def test_a_live_primary_refusal_does_not_trigger_a_switch(monkeypatch, status):
    attempted = []

    def serve(request):
        attempted.append(request.url.host)
        if len(attempted) == 1:
            return httpx.Response(200, json=ANSWER)
        return httpx.Response(status)

    monkeypatch.setattr(gate, "stop_node", lambda _: None)
    with httpx.Client(transport=httpx.MockTransport(serve)) as client:
        reads = gate.Reads(client, 1)
        with pytest.raises(AssertionError):
            gate.cutover(PRIMARY, STANDBY, reads)
    assert attempted == ["primary", "primary"]


@pytest.mark.parametrize("stale", ["code_edges", "revoked_tokens"])
def test_primary_does_not_serve_while_either_replica_is_stale(monkeypatch, stale):
    primary, standby = Mock(ch_port=1), Mock(ch_port=2)
    reads = Mock()
    reads.request.return_value = {"status": 200}
    for name in ("sync", "sql", "docker", "wait_clickhouse"):
        monkeypatch.setattr(gate, name, Mock())
    monkeypatch.setattr(
        gate, "snapshot", lambda port, table: "old" if port == 1 and table == stale else "new"
    )
    with pytest.raises(AssertionError, match=stale):
        gate.recover(primary, standby, reads)
    primary.start.assert_not_called()


def test_a_revoked_reader_cannot_receive_a_path_or_be_readmitted():
    for response in (httpx.Response(401, text=EDGE["path"]), httpx.Response(200, json=ANSWER)):
        with httpx.Client(transport=httpx.MockTransport(lambda _, r=response: r)) as client:
            with pytest.raises(AssertionError):
                gate.Reads(client, 1).denied(STANDBY, "before")


def test_attempts_keep_the_failure_and_omit_source_and_credentials():
    def serve(request):
        if request.url.host == "primary":
            raise httpx.ConnectError("private connection")
        return httpx.Response(200, json=ANSWER)

    with httpx.Client(transport=httpx.MockTransport(serve)) as client:
        reads = gate.Reads(client, 1)
        unavailable = reads.request(PRIMARY, "switch")
        served = reads.request(STANDBY, "failover")
    assert unavailable["status"] is None and unavailable["transport"] == "ConnectError"
    assert served["status"] == 200 and served["callers"] == 1
    report = json.dumps(reads.attempts)
    assert "private" not in report and "probe" not in report and "double" not in report


def test_explicit_node_name_overrides_an_inherited_container_name(monkeypatch):
    from scripts.gates import mixed_version

    run = Mock()
    monkeypatch.setenv("LOOM_CH_CONTAINER", "unrelated")
    monkeypatch.setattr(mixed_version.subprocess, "run", run)
    monkeypatch.setattr(mixed_version, "wait_clickhouse", Mock())
    with mixed_version.clickhouse(False, name="drill-primary"):
        pass
    create, start, remove = (call.args[0] for call in run.call_args_list)
    assert create[create.index("--name") + 1] == "drill-primary" and "unrelated" not in create
    assert start == ["docker", "start", "drill-primary"]
    assert remove == ["docker", "rm", "-f", "-v", "drill-primary"]


def test_timings_keep_outage_samples_separate_from_the_failed_connection():
    attempts = [{"phase": "switch", "elapsed_ms": 5000, "status": None}]
    attempts.extend({"phase": "outage", "elapsed_ms": n, "status": 200} for n in range(20, 0, -1))
    assert gate.timings(attempts) == {"outage": {"n": 20, "p50_ms": 10, "p95_ms": 19}}


def test_live_check_includes_the_terminal_denial_in_the_deadline(monkeypatch):
    clock = iter([0, 1, 1.5, 20, 21.000001])
    monkeypatch.setattr(
        gate, "time", SimpleNamespace(monotonic=lambda: next(clock), sleep=lambda _: None)
    )
    replies = iter([httpx.Response(200, json=ANSWER), httpx.Response(401)])
    with httpx.Client(transport=httpx.MockTransport(lambda _: next(replies))) as client:
        reads = gate.Reads(client, 1)
        with pytest.raises(ValueError, match="refresh deadline"):
            reads.denied(PRIMARY, "before", refreshing=True)
    assert [r["status"] for r in reads.attempts] == [200, 401]

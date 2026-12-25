"""Offline checks on a minimal recorded run with one read per latency phase."""

from __future__ import annotations

import hashlib
import json

import pytest

from scripts.gates._code_failover_evidence import timings, verify


@pytest.fixture
def report():
    rows = []

    def add(phase, node, identity="viewer", status=200):
        row = {
            "phase": phase,
            "node": node,
            "identity": identity,
            "status": status,
            "attempt_id": f"{len(rows) + 1:032x}",
            "start_ms": len(rows) * 100 + 1,
            "elapsed_ms": len(rows) + 1,
        }
        if status is None:
            row["transport"] = "ConnectError"
        elif status == 401:
            row["disclosed"] = False
        else:
            row.update(
                seed_matches=True,
                repair_pending=False,
                repair_unread=False,
                epistemic="lower_bound",
                callers=int(phase != "lag"),
            )
            if phase != "lag":
                row.update(
                    caller_matches=True,
                    confidence=0.875 if phase in ("replacement", "rejoined") else 1.0,
                )
        rows.append(row)

    add("published", "primary")
    add("lag", "standby")
    for node in ("primary", "standby"):
        add("warm", node, "before")
        add("warm", node, "during")
    for node in ("primary", "standby"):
        add("revocation", node, "before", 401)
    add("baseline", "primary")
    add("switch", "primary", status=None)
    add("failover", "standby")
    add("revocation", "standby", "before", 401)
    add("outage", "standby")
    add("revocation", "standby", "during")
    add("revocation", "standby", "during", 401)
    add("replacement", "standby")
    for node in ("primary", "standby"):
        add("revocation", node, "before", 401)
        add("revocation", node, "during", 401)
    add("rejoined", "primary")
    return {
        "passed": True,
        "single_host": True,
        "run_id": "a" * 32,
        "samples": 1,
        "replication_queue_at_lag": 1,
        "attempts": rows,
        "timings": timings(rows),
    }


def external(report):
    raw = json.dumps(report | {"single_host": False}).encode()
    receipt = {
        "run_id": report["run_id"],
        "report_sha256": hashlib.sha256(raw).hexdigest(),
        "primary": {"host": "b" * 32, "volume": "c" * 32},
        "standby": {"host": "d" * 32, "volume": "e" * 32},
        "stopped_ms": 1100,
        "restart_ms": 1550,
    }
    return raw, receipt


def test_only_an_external_report_with_its_own_placement_receipt_checks_out(report):
    local = json.dumps(report).encode()
    raw, receipt = external(report)
    assert verify(local).startswith("Single-host")
    assert verify(raw, receipt).startswith("Separate host")
    with pytest.raises(ValueError):
        verify(local, receipt)
    with pytest.raises(ValueError):
        verify(raw)
    with pytest.raises(ValueError):
        verify(raw + b"\n", receipt)


@pytest.mark.parametrize("key", ["host", "volume"])
def test_distinct_roles_cannot_be_on_one_host_or_volume(report, key):
    raw, receipt = external(report)
    receipt["primary"][key] = receipt["standby"][key]
    with pytest.raises(ValueError, match="distinct"):
        verify(raw, receipt)


@pytest.mark.parametrize("change", [{"stopped_ms": 1300}, {"restart_ms": 1500}])
def test_outage_must_cover_the_reads_and_the_replacement(report, change):
    raw, receipt = external(report)
    with pytest.raises(ValueError, match="outside"):
        verify(raw, receipt | change)


@pytest.mark.parametrize("value", [0, None, False, -1, float("nan"), float("inf"), "unknown"])
def test_no_zero_or_fabricated_latency_even_with_matching_percentiles(report, value):
    report["attempts"][-1]["elapsed_ms"] = value
    report["timings"] = timings(report["attempts"])
    with pytest.raises(ValueError, match="latency"):
        verify(json.dumps(report).encode())


@pytest.mark.parametrize(
    "index,change",
    [
        (-1, {"attempt_id": f"{1:032x}"}),
        (-1, {"start_ms": 1}),
        (-1, {"confidence": 1.0}),
        (-1, {"caller_matches": False}),
        (1, {"repair_pending": True}),
        (1, {"epistemic": "exact"}),
        (1, {"seed_matches": False}),
        (6, {"disclosed": True}),
        (6, {"callers": 1}),
        (9, {"transport": "timeout"}),
        (10, {"node": "primary"}),
        (15, {"confidence": 1.0}),
    ],
)
def test_cloned_or_incorrect_attempts_cannot_pass_as_external_evidence(report, index, change):
    report["attempts"][index].update(change)
    with pytest.raises(ValueError):
        verify(*external(report))


def test_summaries_cannot_override_the_raw_reads_or_cover_missing_refusals(report):
    report["timings"]["outage"]["p95_ms"] = 1
    with pytest.raises(ValueError, match="latencies"):
        verify(*external(report))
    report["timings"] = timings(report["attempts"])
    del report["attempts"][-2]
    with pytest.raises(ValueError, match="unexpected observation"):
        verify(*external(report))


def test_verification_never_launches_or_contacts_nodes(report, tmp_path, monkeypatch, capsys):
    import sys

    from scripts.gates import code_failover as gate

    monkeypatch.setattr(gate, "pair", lambda: pytest.fail("started containers"))
    monkeypatch.setattr(gate.httpx, "Client", lambda **kw: pytest.fail("opened HTTP client"))
    report_path, receipt_path = tmp_path / "run.json", tmp_path / "placement.json"
    raw, receipt = external(report)
    report_path.write_bytes(raw)
    receipt_path.write_text(json.dumps(receipt))
    args = ["code_failover", "--placement", str(receipt_path)]
    monkeypatch.setattr(sys, "argv", args)
    with pytest.raises(SystemExit) as caught:
        gate.main()
    assert caught.value.code == 2
    monkeypatch.setattr(sys, "argv", [*args, "--verify", str(report_path)])
    gate.main()
    assert "Separate host" in capsys.readouterr().out


def test_terminal_denial_must_finish_within_the_refresh_deadline(report):
    rows = report["attempts"]
    first = next(
        i
        for i, row in enumerate(rows)
        if row["identity"] == "during" and row["phase"] == "revocation"
    )
    denied = rows[first + 1]
    assert rows[first]["status"] == 200 and denied["status"] == 401
    delay = rows[first]["start_ms"] + 20000 - denied["start_ms"] - denied["elapsed_ms"]
    for row in rows[first + 1 :]:
        row["start_ms"] += delay
    verify(json.dumps(report).encode())
    denied["elapsed_ms"] += 0.001
    with pytest.raises(ValueError, match="refresh deadline"):
        verify(json.dumps(report).encode())


def test_intervals_must_use_whole_microseconds_without_overlap(report):
    first, second = report["attempts"][:2]
    first["elapsed_ms"] = second["start_ms"] - first["start_ms"]
    verify(json.dumps(report).encode())
    first["elapsed_ms"] += 0.0002
    with pytest.raises(ValueError, match="microseconds"):
        verify(json.dumps(report).encode())
    first["elapsed_ms"] = second["start_ms"] - first["start_ms"] + 0.001
    with pytest.raises(ValueError, match="overlapping"):
        verify(json.dumps(report).encode())

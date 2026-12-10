"""The namespace write-contention harness (`bench/write_contention.py`): its reading of the
Postgres log and its gate, on fixed inputs."""

from __future__ import annotations

import argparse
import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from bench import write_contention as wc

T0 = datetime(2026, 1, 1, tzinfo=UTC).timestamp()
WINDOW = [T0, T0 + 60]
OIDS = {"memory_current": 16400, "scope_generations": 16412}

LOG = """\
2025-12-31 23:59:59.900 UTC [120] LOG:  process 120 still waiting for ShareLock on transaction 2400 after 200.0 ms
2025-12-31 23:59:59.900 UTC [120] CONTEXT:  while locking tuple (0,1) in relation "scope_generations"
2026-01-01 00:00:00.200 UTC [126] LOG:  process 126 still waiting for ShareLock on transaction 2419 after 200.081 ms
2026-01-01 00:00:00.200 UTC [126] DETAIL:  Process holding the lock: 119. Wait queue: 126.
2026-01-01 00:00:00.200 UTC [126] CONTEXT:  while locking tuple (0,3) in relation "scope_generations"
2026-01-01 00:00:00.200 UTC [126] STATEMENT:  INSERT INTO loom.scope_generations ...
2026-01-01 00:00:00.250 UTC [127] LOG:  process 127 still waiting for ExclusiveLock on tuple (0,3) of relation 16412 of database 16384 after 200.3 ms
2026-01-01 00:00:00.250 UTC [127] DETAIL:  Process holding the lock: 126. Wait queue: 127.
2026-01-01 00:00:00.300 UTC [130] LOG:  process 130 still waiting for ExclusiveLock on advisory lock [16384,1,2,2] after 201.5 ms
2026-01-01 00:00:00.665 UTC [126] LOG:  process 126 acquired ShareLock on transaction 2419 after 665.477 ms
2026-01-01 00:00:00.665 UTC [126] CONTEXT:  while locking tuple (0,3) in relation "scope_generations"
2026-01-01 00:00:00.700 UTC [131] LOG:  process 131 still waiting for ShareLock on transaction 2500 after 200.2 ms
2026-01-01 00:00:00.700 UTC [131] CONTEXT:  while updating tuple (4,1) in relation "memory_current"
"""


def test_each_logged_wait_in_the_window_has_its_relation_and_how_long_it_waited() -> None:
    lines = wc.in_window(LOG.splitlines(), WINDOW)
    waits = wc.lock_waits(lines, OIDS)
    assert [(w["relation"], w["ms"]) for w in waits] == [
        ("scope_generations", 665.477),  # ended: the acquired line's time
        ("scope_generations", 200.3),  # queued on the tuple lock: named by OID alone
        (None, 201.5),  # an advisory lock names no relation
        ("memory_current", 200.2),  # still waiting when the log ends
    ]


def test_a_log_in_another_time_zone_is_refused() -> None:
    with pytest.raises(SystemExit, match="log_timezone"):
        wc.in_window([LOG.splitlines()[2].replace(" UTC ", " CET ")], WINDOW)


def _report(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    log: str | None,
    codes: dict[str, int],
    *,
    authority: str = "postgres",
    status: dict[str, int] | None = None,
    refusals: int | None = 0,
) -> dict[str, Any]:
    run = {
        "authority": authority,
        "mode": "users",
        "processes": 2,
        "window": WINDOW,
        "requests": 300,
        "rps": 3.3,
        "clickhouse_memory_refusals": refusals,
        "deletes": {"tombstoned": 3, "missed": 1, "failed": 0},
        "relation_oids": OIDS if authority == "postgres" else {},
        "ops": {
            "memory.set": {
                "calls": 200,
                "status": status or {"200": 199, "503": 1},
                "codes_5xx": codes,
            },
            "memory.get": {"calls": 100, "status": {"200": 100}, "codes_5xx": {}},
        },
    }
    probes = [
        {"t": T0 + 1, "kind": "commit", "hold_ms": 4.0, "error": None},
        {"t": T0 + 2, "kind": "commit", "hold_ms": 9.0, "error": "AdmissionMoved"},
        {"t": T0 + 3, "kind": "commit", "hold_ms": 9.0, "error": "RefusalLocked"},
        {"t": T0 + 4, "kind": "send", "hold_ms": 120.0, "error": None},
        {"t": T0 + 4, "kind": "send_fence", "hold_ms": 130.0, "error": None},
        {"t": T0 + 5, "kind": "bulk_call", "passes": 2, "ok": True},
        {"t": T0 - 5, "kind": "commit", "hold_ms": 900.0, "error": "AdmissionMoved"},  # load
    ]
    (tmp_path / "run.json").write_text(json.dumps(run))
    (tmp_path / "probe.jsonl").write_text("\n".join(json.dumps(p) for p in probes))
    pg_log = None
    if log is not None:
        pg_log = tmp_path / "pg.log"
        pg_log.write_text(log)
    args = argparse.Namespace(
        run=tmp_path / "run.json", probe=[tmp_path / "probe.jsonl"], pg_log=pg_log
    )
    wc.report(args)
    out: dict[str, Any] = json.loads(capsys.readouterr().out)
    return out


def test_a_run_under_the_bars_passes(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    out = _report(tmp_path, capsys, "", {"PROJECTION_BEHIND": 1})
    assert out["share_503_pct"] == {"memory.set": 0.5, "memory.get": 0.0}
    # Only the run's window counts: the load's commit is left out.
    assert out["commits_rolled_back"]["commit"] == {
        "of": 3,
        "by_error": {"AdmissionMoved": 1, "RefusalLocked": 1},
    }
    assert out["commit_hold_ms"]["max"] == 9.0
    assert out["send_head_lock_hold_ms"]["max"] == 120.0
    assert out["send_fence_hold_ms"]["max"] == 130.0
    assert out["bulk_returns_to_verdicts"] == {"1": 1}
    assert out["gate"]["passed"] is True


def test_a_contended_write_or_a_long_wait_on_a_gated_table_fails(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    out = _report(tmp_path, capsys, "", {"ADMISSION_CONTENDED": 1})
    assert out["gate"]["no_admission_contended"] is False and out["gate"]["passed"] is False
    out = _report(tmp_path, capsys, LOG, {})
    assert out["lock_waits_over_200ms"] == {
        "scope_generations": 2,
        "ExclusiveLock on advisory lock [16384,1,2,2]": 1,
        "memory_current": 1,
    }
    assert out["gated_lock_wait_ms"]["n"] == 3
    assert out["gate"]["no_gated_lock_wait"] is False and out["gate"]["passed"] is False


def test_a_postgres_run_without_its_log_gives_no_pass(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    out = _report(tmp_path, capsys, None, {})
    assert out["gate"]["no_gated_lock_wait"] is False and out["gate"]["passed"] is False


@pytest.mark.parametrize(
    ("status", "refusals", "failed"),
    [
        ({"200": 199, "500": 1}, 0, "no_other_5xx"),
        ({"200": 199, "transport": 1}, 0, "no_transport_error"),
        (None, 3, "clickhouse_unsaturated"),
        (None, None, "clickhouse_unsaturated"),  # the count failed
    ],
)
def test_another_failure_or_a_saturated_clickhouse_gives_no_pass(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    status: dict[str, int] | None,
    refusals: int | None,
    failed: str,
) -> None:
    out = _report(tmp_path, capsys, "", {}, status=status, refusals=refusals)
    assert out["gate"][failed] is False and out["gate"]["passed"] is False


def test_a_clickhouse_only_run_is_judged_on_its_answers(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    out = _report(tmp_path, capsys, None, {}, authority="clickhouse")
    assert out["lock_waits_over_200ms"] == {}
    assert out["bulk_returns_to_verdicts"] is None
    assert out["send_fence_hold_ms"]["n"] == 1
    assert "no_gated_lock_wait" not in out["gate"] and out["gate"]["passed"] is True
    out = _report(tmp_path, capsys, None, {"ADMISSION_CONTENDED": 1}, authority="clickhouse")
    assert out["gate"]["passed"] is False

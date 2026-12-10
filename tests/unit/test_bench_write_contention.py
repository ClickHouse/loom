"""The namespace write-contention harness (`bench/write_contention.py`): its reading of the
Postgres log and its gate, on fixed inputs."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any

import pytest

from bench import write_contention as wc

LOG = """\
2026-01-01 00:00:00.200 UTC [126] LOG:  process 126 still waiting for ShareLock on transaction 2419 after 200.081 ms
2026-01-01 00:00:00.200 UTC [126] DETAIL:  Process holding the lock: 119. Wait queue: 126.
2026-01-01 00:00:00.200 UTC [126] CONTEXT:  while locking tuple (0,3) in relation "scope_generations"
2026-01-01 00:00:00.200 UTC [126] STATEMENT:  INSERT INTO loom.scope_generations ...
2026-01-01 00:00:00.300 UTC [130] LOG:  process 130 still waiting for ExclusiveLock on advisory lock [16384,1,2,2] after 201.5 ms
2026-01-01 00:00:00.665 UTC [126] LOG:  process 126 acquired ShareLock on transaction 2419 after 665.477 ms
2026-01-01 00:00:00.665 UTC [126] CONTEXT:  while locking tuple (0,3) in relation "scope_generations"
2026-01-01 00:00:00.700 UTC [131] LOG:  process 131 still waiting for ShareLock on transaction 2500 after 200.2 ms
2026-01-01 00:00:00.700 UTC [131] CONTEXT:  while updating tuple (4,1) in relation "memory_current"
"""


def test_each_logged_wait_has_its_relation_and_how_long_it_waited() -> None:
    waits = wc.lock_waits(LOG.splitlines())
    assert [(w["relation"], w["ms"]) for w in waits] == [
        ("scope_generations", 665.477),  # ended: the acquired line's time
        (None, 201.5),  # an advisory lock names no relation
        ("memory_current", 200.2),  # still waiting when the log ends
    ]


def _report(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], log: str | None, codes: dict[str, int]
) -> dict[str, Any]:
    run = {
        "mode": "users",
        "processes": 2,
        "requests": 300,
        "rps": 3.3,
        "ops": {
            "memory.set": {"calls": 200, "status": {"200": 199, "503": 1}, "codes_5xx": codes},
            "memory.get": {"calls": 100, "status": {"200": 100}, "codes_5xx": {}},
        },
    }
    probes = [
        {"kind": "commit", "hold_ms": 4.0, "ok": True},
        {"kind": "commit", "hold_ms": 9.0, "ok": False},
        {"kind": "send", "hold_ms": 120.0, "ok": True},
        {"kind": "bulk_call", "passes": 2, "ok": True},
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
    assert out["commits_rolled_back"] == {"commit": 1, "bulk_commit": 0}
    assert out["send_head_lock_hold_ms"]["max"] == 120.0
    assert out["bulk_returns_to_verdicts"] == {"1": 1}
    assert out["gate"]["passed"] is True


def test_a_contended_write_or_a_long_wait_on_a_gated_table_fails(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    out = _report(tmp_path, capsys, "", {"ADMISSION_CONTENDED": 1})
    assert out["gate"]["no_admission_contended"] is False and out["gate"]["passed"] is False
    out = _report(tmp_path, capsys, LOG, {})
    assert out["lock_waits_over_200ms"] == {
        "scope_generations": 1,
        "ExclusiveLock on advisory lock [16384,1,2,2]": 1,
        "memory_current": 1,
    }
    assert out["gated_lock_wait_ms"]["n"] == 2
    assert out["gate"]["no_gated_lock_wait"] is False and out["gate"]["passed"] is False


def test_a_clickhouse_only_run_is_judged_on_its_answers(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    out = _report(tmp_path, capsys, None, {})
    assert out["lock_waits_over_200ms"] == {}
    assert out["gate"] == {"under_1pct_503": True, "no_admission_contended": True, "passed": True}
    out = _report(tmp_path, capsys, None, {"ADMISSION_CONTENDED": 1})
    assert out["gate"]["passed"] is False

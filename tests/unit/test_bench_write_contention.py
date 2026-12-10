"""The namespace write-contention harness (`bench/write_contention.py`): its probes, its
reading of the Postgres log and its gate, on fixed inputs."""

from __future__ import annotations

import argparse
import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from bench import write_contention as wc
from server.core import lease_writes, pg
from server.memory.app import bulk_set
from server.memory.store import pg_memory, refusals

T0 = datetime(2026, 1, 1, tzinfo=UTC).timestamp()
WINDOW = [T0, T0 + 60]
OIDS = {"memory_current": 16400, "scope_generations": 16412, "org_usage_counts": 16500}
PG_LOG_SETTINGS = {
    "log_lock_waits": "on",
    "deadlock_timeout": "200ms",
    "log_line_prefix": "%m [%p] ",
}
CHECKPOINT = "2026-01-01 00:00:10.000 UTC [100] LOG:  checkpoint starting: time\n"
# The wait `run` makes on its own advisory lock, which the report requires and leaves out.
CANARY = (
    "2026-01-01 00:00:59.200 UTC [140] LOG:  process 140 still waiting for ExclusiveLock on "
    f"advisory lock [16384,0,{wc.CANARY_LOCK},1] after 200.1 ms\n"
    "2026-01-01 00:00:59.500 UTC [140] LOG:  process 140 acquired ExclusiveLock on "
    f"advisory lock [16384,0,{wc.CANARY_LOCK},1] after 500.2 ms\n"
)
# A log of the window with no wait of the run's writes in it.
QUIET = CHECKPOINT + CANARY

LOG = """\
2025-12-31 23:59:59.900 UTC [120] LOG:  process 120 still waiting for ShareLock on transaction 2400 after 200.0 ms
2025-12-31 23:59:59.900 UTC [120] CONTEXT:  while locking tuple (0,1) in relation "scope_generations"
2026-01-01 00:00:00.200 UTC [126] LOG:  process 126 still waiting for ShareLock on transaction 2419 after 200.081 ms
2026-01-01 00:00:00.200 UTC [126] DETAIL:  Process holding the lock: 119. Wait queue: 126.
2026-01-01 00:00:00.200 UTC [126] CONTEXT:  while locking tuple (0,3) in relation "scope_generations"
2026-01-01 00:00:00.200 UTC [126] STATEMENT:  INSERT INTO loom.scope_generations ...
2026-01-01 00:00:00.250 UTC [127] LOG:  process 127 still waiting for ExclusiveLock on tuple (0,3) of relation 16412 of database 16384 after 200.3 ms
2026-01-01 00:00:00.250 UTC [127] DETAIL:  Process holding the lock: 126. Wait queue: 127.
2026-01-01 00:00:00.300 UTC [130] LOG:  process 130 still waiting for ExclusiveLock on advisory lock [16384,1,2,1] after 201.5 ms
2026-01-01 00:00:00.400 UTC [132] LOG:  process 132 still waiting for ShareLock on advisory lock [16384,0,9,1] after 200.4 ms
2026-01-01 00:00:00.665 UTC [126] LOG:  process 126 acquired ShareLock on transaction 2419 after 665.477 ms
2026-01-01 00:00:00.665 UTC [126] CONTEXT:  while locking tuple (0,3) in relation "scope_generations"
2026-01-01 00:00:00.700 UTC [131] LOG:  process 131 still waiting for ShareLock on transaction 2500 after 200.2 ms
2026-01-01 00:00:00.700 UTC [131] CONTEXT:  while updating tuple (4,1) in relation "memory_current"
2026-01-01 00:00:00.800 UTC [133] LOG:  process 133 still waiting for ShareLock on transaction 2510 after 200.6 ms
2026-01-01 00:00:00.800 UTC [133] CONTEXT:  while locking tuple (0,2) in relation "org_usage_counts"
"""


def test_each_logged_wait_in_the_window_has_its_relation_and_how_long_it_waited() -> None:
    lines = wc.in_window(LOG.splitlines(), WINDOW)
    waits = wc.lock_waits(lines, OIDS)
    assert [(w["relation"], w["ms"]) for w in waits] == [
        ("scope_generations", 665.477),  # ended: the acquired line's time
        ("scope_generations", 200.3),  # queued on the tuple lock: named by OID alone
        (None, 201.5),  # an advisory lock names no relation
        (None, 200.4),
        ("memory_current", 200.2),
        ("org_usage_counts", 200.6),  # still waiting when the log ends
    ]


@pytest.mark.parametrize(
    ("key", "logged"),
    [
        # hashtextextended of the refusal scopes of org00's and org01's user '-'
        (-2246650495076942488, "3771878215,712752488"),
        (5015292327918828384, "1167713740,3528981344"),
    ],
)
def test_an_advisory_key_reads_as_the_log_prints_it(key: int, logged: str) -> None:
    assert wc.advisory_key(key) == logged


def test_a_log_in_another_time_zone_is_refused() -> None:
    with pytest.raises(SystemExit, match="log_timezone"):
        wc.in_window([LOG.splitlines()[2].replace(" UTC ", " CET ")], WINDOW)


@pytest.mark.parametrize(
    "lines",
    [
        # `docker logs -t` puts its own stamp first.
        ["2026-01-01T00:00:00.200000000Z " + line for line in LOG.splitlines()],
        # log_line_prefix '%t [%p] ': no fraction of a second.
        [line.replace(".200 UTC", " UTC") for line in LOG.splitlines()[2:4]],
        [],
    ],
)
def test_a_log_with_no_stamped_line_is_refused(lines: list[str]) -> None:
    with pytest.raises(SystemExit, match="%m"):
        wc.in_window(lines, WINDOW)


def _report(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    log: str | None,
    codes: dict[str, int],
    *,
    authority: str = "postgres",
    status: dict[str, int] | None = None,
    refusals: int | None = 0,
    load: float = 12.0,
    stall: float | None = 0.5,
    log_settings: dict[str, str] | None = None,
    pg_probes: bool | None = None,
) -> dict[str, Any]:
    if pg_probes is None:
        pg_probes = authority == "postgres"
    if log_settings is None:
        log_settings = PG_LOG_SETTINGS if authority == "postgres" else {}
    run = {
        "authority": authority,
        "mode": "users",
        "processes": 2,
        "window": WINDOW,
        "requests": 300,
        "rps": 3.3,
        "host_load_1m_max": load,
        "host_cores": 32,
        "host_memory_stall_pct_max": stall,
        "clickhouse_memory_refusals": refusals,
        "deletes": {"tombstoned": 3, "missed": 1, "failed": 0},
        "relation_oids": OIDS if authority == "postgres" else {},
        "pg_log_settings": log_settings,
        "refusal_locks": {"1,2": "org00/-"},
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
    # Only a Postgres transaction times a commit or a send's heads.
    if not pg_probes:
        probes = [p for p in probes if p["kind"] not in wc.PG_PROBES]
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
    out = _report(tmp_path, capsys, QUIET, {"PROJECTION_BEHIND": 1})
    assert out["pg_log_lines_read"] == 3
    assert out["lock_waits_over_200ms"] == {}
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
    out = _report(tmp_path, capsys, QUIET, {"ADMISSION_CONTENDED": 1})
    assert out["gate"]["no_admission_contended"] is False and out["gate"]["passed"] is False
    out = _report(tmp_path, capsys, LOG + CANARY, {})
    assert out["lock_waits_over_200ms"] == {
        "scope_generations": 2,
        "ExclusiveLock on the refusal lock of user org00/-": 1,
        "ShareLock on advisory lock [16384,0,9,1]": 1,  # not a refusal lock: as logged
        "memory_current": 1,
        "org_usage_counts": 1,
    }
    assert out["gated_lock_wait_ms"]["n"] == 4
    assert out["gate"]["no_gated_lock_wait"] is False and out["gate"]["passed"] is False


def test_a_postgres_run_without_its_log_gives_no_pass(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    out = _report(tmp_path, capsys, None, {})
    assert out["gate"]["no_gated_lock_wait"] is False and out["gate"]["passed"] is False


def test_a_postgres_log_without_the_runs_own_wait_is_refused(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    with pytest.raises(SystemExit, match="own advisory lock"):
        _report(tmp_path, capsys, CHECKPOINT, {})


@pytest.mark.parametrize(
    ("status", "refusals", "load", "stall", "failed"),
    [
        ({"200": 199, "500": 1}, 0, 12.0, 0.5, "no_other_5xx"),
        ({"200": 199, "transport": 1}, 0, 12.0, 0.5, "no_transport_error"),
        (None, 3, 12.0, 0.5, "clickhouse_unsaturated"),
        (None, None, 12.0, 0.5, "clickhouse_unsaturated"),  # the count failed
        (None, 0, 32.0, 0.5, "host_unsaturated"),  # as much runnable work as cores
        (None, 0, 12.0, 5.0, "host_unsaturated"),  # swapping
        (None, 0, 12.0, None, "host_unsaturated"),  # not sampled
    ],
)
def test_another_failure_or_a_saturated_store_or_host_gives_no_pass(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    status: dict[str, int] | None,
    refusals: int | None,
    load: float,
    stall: float | None,
    failed: str,
) -> None:
    out = _report(
        tmp_path, capsys, QUIET, {}, status=status, refusals=refusals, load=load, stall=stall
    )
    assert out["gate"][failed] is False and out["gate"]["passed"] is False


def test_a_clickhouse_only_run_is_judged_on_its_answers(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    out = _report(tmp_path, capsys, None, {}, authority="clickhouse")
    assert out["lock_waits_over_200ms"] == {} and out["pg_log_lines_read"] is None
    assert out["bulk_returns_to_verdicts"] is None
    assert out["send_fence_hold_ms"]["n"] == 1
    assert "no_gated_lock_wait" not in out["gate"] and out["gate"]["passed"] is True
    out = _report(tmp_path, capsys, None, {"ADMISSION_CONTENDED": 1}, authority="clickhouse")
    assert out["gate"]["passed"] is False


@pytest.mark.parametrize(
    "log_settings",
    [
        {**PG_LOG_SETTINGS, "log_lock_waits": "off"},
        {**PG_LOG_SETTINGS, "deadlock_timeout": "1s"},
        {**PG_LOG_SETTINGS, "log_line_prefix": "%t "},
        {},  # a run that did not record them
    ],
)
def test_a_postgres_run_logged_in_a_way_the_report_cannot_read_is_refused(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], log_settings: dict[str, str]
) -> None:
    with pytest.raises(SystemExit, match="the run's Postgres had"):
        _report(tmp_path, capsys, QUIET, {}, log_settings=log_settings)


@pytest.mark.parametrize(("authority", "pg_probes"), [("postgres", False), ("clickhouse", True)])
def test_a_run_labelled_with_another_authority_than_its_servers_is_refused(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], authority: str, pg_probes: bool
) -> None:
    with pytest.raises(SystemExit, match="LOOM_STORAGE_AUTHORITY"):
        _report(tmp_path, capsys, QUIET, {}, authority=authority, pg_probes=pg_probes)


class Refused(Exception):
    pass


async def test_the_probes_time_a_rolled_back_commit_and_a_send_with_its_fence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Stand-ins that call each other the way the real ones do, through the module
    # attributes the probes replace.
    @asynccontextmanager
    async def transaction() -> AsyncIterator[str]:
        yield "conn"

    @asynccontextmanager
    async def fenced_many(*args: Any, **kwargs: Any) -> AsyncIterator[Any]:
        yield lambda uncertain: None

    async def lock_postgres(*args: Any, **kwargs: Any) -> None:
        pass

    async def heads_on_connection(*args: Any, **kwargs: Any) -> dict[Any, Any]:
        return {}

    async def commit_versions(*args: Any, **kwargs: Any) -> None:
        async with pg.transaction() as conn:
            await refusals.lock_postgres(conn, [])
            raise Refused

    @asynccontextmanager
    async def publication(*args: Any, embeddings: bool = False) -> AsyncIterator[list[Any]]:
        async with lease_writes.fenced_many([]), pg.transaction() as conn:
            await refusals.lock_postgres(conn, [])
            if embeddings:
                await pg_memory.heads_on_connection(conn, [], lock=True)
            yield []

    monkeypatch.setattr(pg, "transaction", transaction)
    monkeypatch.setattr(lease_writes, "fenced_many", fenced_many)
    monkeypatch.setattr(refusals, "lock_postgres", lock_postgres)
    monkeypatch.setattr(refusals, "publication", publication)
    monkeypatch.setattr(pg_memory, "heads_on_connection", heads_on_connection)
    monkeypatch.setattr(pg_memory, "commit_versions", commit_versions)
    # Not called here: set so that the end of the test puts them back.
    monkeypatch.setattr(bulk_set, "_bulk_set_once", bulk_set._bulk_set_once)
    monkeypatch.setattr(bulk_set, "_write_batch", bulk_set._write_batch)
    path = tmp_path / "p.jsonl"
    with path.open("a") as out:
        wc.install_probes(out)
        with pytest.raises(Refused):
            await pg_memory.commit_versions([], [])
        async with refusals.publication(None, [], embeddings=True):
            pass
        async with refusals.publication(None, []):  # a send with no vectors: not timed
            pass
    records = [json.loads(line) for line in path.read_text().splitlines()]
    assert [(r["kind"], r["error"]) for r in records] == [
        ("commit", "Refused"),
        ("send", None),
        ("send_fence", None),
    ]

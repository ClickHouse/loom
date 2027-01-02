"""A ClickHouse database pair of a test's own for the native backup tests, and the
`loom backup` commands those tests run as an operator does (`server/cli/backup.py`).

`own_database` creates `loom_it_backup_<hex>` and `loom_it_backupt_<hex>`, migrates them
under the ClickHouse authority with `loom migrate`, points this process's settings and
module client at them with `backup_destination` on the `backups` disk
(`dev/clickhouse-ci/backups.xml`), and drops both with `SYNC` at teardown. The session's
shared database, which the server under test and later tests use, is never backed up,
dropped or restored: its workers' heartbeats would make a restore refuse. Skips without
LOOM_CH_HOST or without the `backups` disk.
"""

from __future__ import annotations

import contextlib
import json
import os
import subprocess
import sys
import uuid
from collections.abc import AsyncIterator, Iterable
from dataclasses import dataclass
from pathlib import Path

import pytest

from server.core import ch as ch_core
from server.core import namespace_write_marks, pg_mirrors, rmt_carry
from server.settings import settings
from tests.integration._resources import ch_client_from_env

ROOT = Path(__file__).resolve().parents[2]
DESTINATION = "disk:backups"


@dataclass
class OwnDatabase:
    """The pair, the environment `loom` runs under against it, and a connected
    `server.core.ch` client on it."""

    names: tuple[str, str]
    env: dict[str, str]
    ch: ch_core.CHClient

    def loom(self, *args: str) -> subprocess.CompletedProcess[str]:
        """`loom <args>` against the pair."""
        return subprocess.run(
            [sys.executable, "-m", "server.cli", *args],
            cwd=ROOT,
            env=self.env,
            capture_output=True,
            text=True,
            timeout=900,
        )

    def backup_run(self, *groups: str, full: bool = False) -> dict[str, str]:
        """`loom backup run` of `groups`, each of which must complete: its path by group."""
        flags = [arg for group in groups for arg in ("--group", group)]
        done = self.loom("backup", "run", *flags, *(["--full"] if full else []), "--json")
        assert done.returncode == 0, done.stdout + done.stderr
        ends = [json.loads(line) for line in done.stdout.splitlines() if line.startswith("{")]
        assert [(e["group"], e["status"]) for e in ends] == [(g, "completed") for g in groups]
        return {e["group"]: e["path"] for e in ends}

    def lose(self) -> None:
        """Drop the pair and create it empty: a lost database a restore goes into. A
        fresh ClickHouse would have neither; on this one the migrate refuses a database
        name it cannot find while another Loom schema is here."""
        admin = ch_client_from_env(database="")
        try:
            for name in self.names:
                admin.command(f"DROP DATABASE IF EXISTS {name} SYNC")
                admin.command(f"CREATE DATABASE {name}")
        finally:
            admin.close()

    def restore(self, paths: dict[str, str]) -> subprocess.CompletedProcess[str]:
        """`loom backup restore --apply` of one path per group into the lost pair."""
        sources = [arg for group, path in paths.items() for arg in ("--from", f"{group}={path}")]
        done = self.loom("backup", "restore", *sources, "--apply")
        assert done.returncode == 0, done.stdout + done.stderr
        return done

    def fold_probe_backup_restore(self, *groups: str) -> dict[str, str]:
        """Back up `groups` (each run folds and probes its tables first), lose the pair and
        restore it from those paths: the paths by group."""
        paths = self.backup_run(*groups)
        self.lose()
        self.restore(paths)
        return paths


def _env(names: tuple[str, str]) -> dict[str, str]:
    return {
        **os.environ,
        "LOOM_CH_DATABASE": names[0],
        "LOOM_CH_TELEMETRY_DATABASE": names[1],
        "LOOM_STORAGE_AUTHORITY": "clickhouse",
        "LOOM_BACKUP_DESTINATION": DESTINATION,
        "LOOM_CH_CLUSTER": "",
    }


def _create(names: Iterable[str]) -> list[str]:
    admin = ch_client_from_env(database="")
    created: list[str] = []
    try:
        if not admin.query("SELECT name FROM system.disks WHERE name = 'backups'").result_rows:
            pytest.skip("this ClickHouse has no 'backups' disk (dev/clickhouse-ci/backups.xml)")
        for name in names:
            admin.command(f"CREATE DATABASE {name}")
            created.append(name)
    finally:
        admin.close()
    return created


def _drop(names: Iterable[str]) -> None:
    admin = ch_client_from_env(database="")
    try:
        for name in names:
            with contextlib.suppress(Exception):
                admin.command(f"DROP DATABASE IF EXISTS {name} SYNC")
    finally:
        admin.close()


@pytest.fixture
async def own_database(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[OwnDatabase]:
    os.environ.get("LOOM_CH_HOST") or pytest.skip("LOOM_CH_HOST not set")
    suffix = uuid.uuid4().hex
    names = (f"loom_it_backup_{suffix}", f"loom_it_backupt_{suffix}")
    created = _create(names)
    connected: list[ch_core.CHClient] = []
    # A watcher from an earlier test can write carry_acks between the restore's
    # TRUNCATE and RESTORE when the logical database names change.
    rmt_carry.reset_for_tests()
    # The marks earlier tests left in this process's buffer are flushed on a timer.
    namespace_write_marks._reset_for_tests()
    try:
        for setting, value in {
            "ch_database": names[0],
            "ch_telemetry_database": names[1],
            "storage_authority": "clickhouse",
            "backup_destination": DESTINATION,
            "ch_cluster": "",
        }.items():
            monkeypatch.setattr(settings, setting, value)
        # A ClickHouse-authority deployment holds no security mirror: one an earlier test
        # registered would make its reads wait on deliveries this pair has no sender for.
        monkeypatch.setattr(pg_mirrors, "_mirrors", {})
        own = OwnDatabase(names, _env(names), ch_core.CHClient())
        migrated = own.loom("migrate")
        assert migrated.returncode == 0, migrated.stdout + migrated.stderr
        monkeypatch.setattr(ch_core, "_ch", own.ch)
        await own.ch.connect()
        connected.append(own.ch)
        yield own
    finally:
        rmt_carry.reset_for_tests()
        for ch in connected:
            await ch.disconnect()
        _drop(created)

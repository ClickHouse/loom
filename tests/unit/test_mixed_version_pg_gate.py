"""The Postgres mixed-version gate's own pieces: where it skips, how it starts and removes
its stores, how its builds serve, and how it judges what the builds answered and what
ClickHouse holds."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from scripts.gates import mixed_version_pg as gate


def test_without_docker_the_gate_skips_with_exit_0(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(gate.shutil, "which", lambda _name: None)
    assert gate.main([]) == 0
    assert "skipped" in capsys.readouterr().out


def test_with_require_the_gate_fails_where_it_cannot_run(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(gate.shutil, "which", lambda _name: None)
    assert gate.main(["--require"]) == 1
    assert "cannot run" in capsys.readouterr().out


def test_a_servers_environment_puts_it_in_the_shared_deployment_with_one_lane(
    tmp_path: Path,
) -> None:
    server = gate.PgServer("base", tmp_path, 18123, tmp_path, "postgres://loom@127.0.0.1/loom")
    env = server.env()
    assert env["LOOM_STORAGE_AUTHORITY"] == "postgres"
    assert env["LOOM_PG_DSN"] == "postgres://loom@127.0.0.1/loom"
    assert env["LOOM_PG_DURABILITY"] == "local"
    assert env["LOOM_PG_PUBLISH_LANES"] == "1"
    # One deployment: the workers run in whichever process holds their lease, in a child
    # process as the chart runs them, and move soon after their holder is killed.
    assert (env["LOOM_BACKGROUND_WORKERS"], env["LOOM_DEPLOYMENT"]) == ("auto", "1")
    assert "LOOM_WORKERS_PROCESS" not in env
    assert env["LOOM_SUPERVISOR_LEASE_TTL_S"] == "24"
    assert "LOOM_CONFLICT_THRESHOLD" not in env


def test_the_stores_keep_their_data_in_memory_and_go_by_their_names(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[list[str]] = []

    def run(cmd: list[str], **_kwargs: object) -> subprocess.CompletedProcess[bytes]:
        calls.append(cmd)
        return subprocess.CompletedProcess(cmd, 0)

    monkeypatch.setattr(gate.subprocess, "run", run)
    monkeypatch.setattr(gate, "_free_port", lambda: 15432)
    assert "/var/lib/clickhouse:rw,size=2g,uid=101,gid=101" in gate.CH_OPTIONS
    with gate.postgres(False, "gate-pg") as dsn:
        assert dsn.endswith("@127.0.0.1:15432/loom")
    pg_run = calls[0]
    assert pg_run[:2] == ["docker", "run"] and "gate-pg" in pg_run
    assert "/var/lib/postgresql/data:rw,size=1g" in pg_run and "fsync=off" in pg_run
    assert calls[-1] == ["docker", "rm", "-f", "-v", "gate-pg"]


def test_a_postgres_that_never_answers_stops_the_run_and_is_removed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[list[str]] = []

    def run(cmd: list[str], **_kwargs: object) -> subprocess.CompletedProcess[bytes]:
        calls.append(cmd)
        return subprocess.CompletedProcess(cmd, 0)

    monkeypatch.setattr(gate.subprocess, "run", run)
    monkeypatch.setattr(gate, "_free_port", lambda: 15432)
    monkeypatch.setattr(gate, "_wait", lambda *_args: None)
    with pytest.raises(RuntimeError, match="Postgres did not start"), gate.postgres(False, "pg"):
        pass
    assert calls[-1] == ["docker", "rm", "-f", "-v", "pg"]


def test_a_lease_holder_names_its_process() -> None:
    assert gate.holder_pid("runner-7:4242:0a1b2c3d") == 4242


def test_a_revision_clickhouse_lacks_is_missed() -> None:
    committed = {("id-1", "1"), ("id-1", "2"), ("id-2", "1")}
    published = {("id-1", "1"), ("id-2", "1"), ("id-3", "1")}
    assert gate.missed(committed, published) == ["id-1 2"]


# Two keys, the first revised: what each build answered, and the stores holding all of it.
WRITTEN = [("k0", "id-1", "1"), ("k1", "id-2", "1"), ("k0", "id-1", "2")]
JOURNAL = {("id-1", "1"), ("id-2", "1"), ("id-1", "2")}
HEADS = {("k0", "id-1", "2"), ("k1", "id-2", "1")}


def test_every_acknowledged_write_journalled_and_published_loses_nothing() -> None:
    assert gate.lost(WRITTEN, JOURNAL, HEADS, JOURNAL, HEADS) == []


def test_a_write_a_build_acknowledged_that_the_journal_lacks_is_lost() -> None:
    # The revision went somewhere the journal and the lanes do not read; the other revisions
    # keep the journal from being empty.
    journal = JOURNAL - {("id-1", "2")}
    heads = {("k0", "id-1", "1"), ("k1", "id-2", "1")}
    assert gate.lost(WRITTEN, journal, heads, journal, heads) == ["id-1 2", "k0 id-1 2"]


def test_a_journal_revision_or_head_clickhouse_lacks_is_lost() -> None:
    versions = JOURNAL - {("id-2", "1")}
    rows = HEADS - {("k0", "id-1", "2")}
    assert gate.lost(WRITTEN, JOURNAL, HEADS, versions, rows) == ["id-2 1", "k0 id-1 2"]


def test_an_audit_row_held_twice_is_named() -> None:
    assert gate.twice({"a" * 64: 1, "b" * 64: 2}) == ["b" * 64]

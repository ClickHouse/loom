"""The Postgres mixed-version gate's own pieces: where it skips, how it starts and removes
its stores, how its builds serve, and how it judges what ClickHouse holds."""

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


def test_both_builds_serve_one_deployment_with_one_lane(tmp_path: Path) -> None:
    server = gate.PgServer("base", tmp_path, 18123, tmp_path, "postgres://loom@127.0.0.1/loom")
    env = server.env()
    assert env["LOOM_STORAGE_AUTHORITY"] == "postgres"
    assert env["LOOM_PG_DSN"] == "postgres://loom@127.0.0.1/loom"
    assert env["LOOM_PG_PUBLISH_LANES"] == "1"
    # One deployment: the workers run in whichever process holds their lease.
    assert (env["LOOM_BACKGROUND_WORKERS"], env["LOOM_DEPLOYMENT"]) == ("auto", "1")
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
    monkeypatch.setattr(gate, "wait_clickhouse", lambda _port: None)
    stores = gate.Stores(keep=False)
    assert stores.clickhouse() == 15432
    assert stores.postgres().endswith("@127.0.0.1:15432/loom")
    ch_run, pg_run = (c for c in calls if c[:2] == ["docker", "run"])
    assert "/var/lib/clickhouse:rw,size=2g,uid=101,gid=101" in ch_run
    assert "/var/lib/postgresql/data:rw,size=1g" in pg_run and "fsync=off" in pg_run
    calls.clear()
    stores.close()
    assert calls == [["docker", "rm", "-f", "-v", name] for name in stores.names]
    assert stores.names == [f"{stores.prefix}-ch", f"{stores.prefix}-pg"]


def test_a_lease_holder_names_its_process() -> None:
    assert gate.holder_pid("runner-7:4242:0a1b2c3d") == 4242


def test_a_revision_clickhouse_lacks_is_missed() -> None:
    committed = {("ns", "id-1", "1"), ("ns", "id-1", "2"), ("ns", "id-2", "1")}
    published = {("ns", "id-1", "1"), ("ns", "id-2", "1"), ("ns", "id-3", "1")}
    assert gate.missed(committed, published) == ["ns id-1 2"]


def test_an_audit_row_held_twice_is_named() -> None:
    assert gate.twice({"a" * 64: 1, "b" * 64: 2}) == ["b" * 64]

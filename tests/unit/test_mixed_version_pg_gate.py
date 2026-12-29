"""The Postgres mixed-version gate's own pieces: where it skips, how it starts and removes
its stores, how its builds serve, and how it judges what the builds answered and what
ClickHouse holds."""

from __future__ import annotations

import contextlib
import os
import subprocess
from collections.abc import Iterator
from datetime import UTC, datetime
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


def test_the_gate_starts_each_store_in_memory_under_its_own_name(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    started: dict[str, object] = {}

    @contextlib.contextmanager
    def clickhouse(
        keep: bool, *, run_options: tuple[str, ...] = (), name: str = ""
    ) -> Iterator[int]:
        started["clickhouse"] = (keep, name, run_options)
        yield 18123

    @contextlib.contextmanager
    def postgres(keep: bool, name: str) -> Iterator[str]:
        started["postgres"] = (keep, name)
        yield "postgres://loom@127.0.0.1:15432/loom"

    def no_builds(*_args: object) -> Path:
        raise RuntimeError("no builds in a unit test")

    monkeypatch.setattr(gate.shutil, "which", lambda name: f"/usr/bin/{name}")
    monkeypatch.setattr(
        gate.subprocess, "run", lambda cmd, **_: subprocess.CompletedProcess(cmd, 0)
    )
    monkeypatch.setattr(gate, "clickhouse", clickhouse)
    monkeypatch.setattr(gate, "postgres", postgres)
    monkeypatch.setattr(gate, "base_tree", no_builds)
    with pytest.raises(RuntimeError, match="no builds"):
        gate.main(["--base", "0123abcd"])
    name = f"loom-mixed-pg-{os.getpid()}"
    assert started == {
        "clickhouse": (False, f"{name}-ch", gate.CH_OPTIONS),
        "postgres": (False, f"{name}-pg"),
    }
    assert "/var/lib/clickhouse:rw,size=2g,uid=101,gid=101" in gate.CH_OPTIONS


def test_postgres_keeps_its_data_in_memory_and_goes_by_its_name(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[list[str]] = []

    def run(cmd: list[str], **_kwargs: object) -> subprocess.CompletedProcess[bytes]:
        calls.append(cmd)
        return subprocess.CompletedProcess(cmd, 0)

    monkeypatch.setattr(gate.subprocess, "run", run)
    monkeypatch.setattr(gate, "_free_port", lambda: 15432)
    with gate.postgres(False, "gate-pg") as dsn:
        assert dsn.endswith("@127.0.0.1:15432/loom")
    create = calls[0]
    assert create[:2] == ["docker", "create"] and "gate-pg" in create
    assert "/var/lib/postgresql/data:rw,size=1g" in create and "fsync=off" in create
    assert calls[1] == ["docker", "start", "gate-pg"]
    assert calls[-1] == ["docker", "rm", "-f", "-v", "gate-pg"]


@pytest.mark.parametrize("failing", ["create", "start"])
def test_postgres_is_removed_only_once_this_run_created_it(
    monkeypatch: pytest.MonkeyPatch, failing: str
) -> None:
    calls: list[list[str]] = []

    def run(cmd: list[str], **_kwargs: object) -> subprocess.CompletedProcess[bytes]:
        calls.append(cmd)
        if cmd[:2] == ["docker", failing]:
            raise subprocess.CalledProcessError(125, cmd)
        return subprocess.CompletedProcess(cmd, 0)

    monkeypatch.setattr(gate.subprocess, "run", run)
    monkeypatch.setattr(gate, "_free_port", lambda: 15432)
    with pytest.raises(subprocess.CalledProcessError), gate.postgres(False, "pg"):
        pytest.fail("a failed container start must not yield a store")
    if failing == "create":
        # The name is another container's: it is left alone.
        assert [cmd[:2] for cmd in calls] == [["docker", "create"]]
    else:
        # A start that fails, such as on a port taken since `_free_port`, leaves this run's
        # container, removed with it.
        assert calls[1:] == [["docker", "start", "pg"], ["docker", "rm", "-f", "-v", "pg"]]


@pytest.mark.parametrize("failing", ["create", "start"])
def test_a_failed_docker_step_shows_docker_s_message(
    monkeypatch: pytest.MonkeyPatch, failing: str
) -> None:
    says = "Error response from daemon: Bind for 127.0.0.1:15432 failed: port is already allocated"
    calls: list[list[str]] = []

    def run(cmd: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
        calls.append(cmd)
        if cmd[:2] == ["docker", failing]:
            raise subprocess.CalledProcessError(125, cmd, stderr=says + "\n")
        return subprocess.CompletedProcess(cmd, 0)

    monkeypatch.setattr(gate.subprocess, "run", run)
    monkeypatch.setattr(gate, "_free_port", lambda: 15432)
    with pytest.raises(subprocess.CalledProcessError) as raised, gate.postgres(False, "pg"):
        pytest.fail("a failed container start must not yield a store")
    assert raised.value.__notes__ == [says]
    removed = [] if failing == "create" else [["docker", "rm", "-f", "-v", "pg"]]
    assert calls[1 if failing == "create" else 2 :] == removed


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


def test_a_build_replays_the_redactions_in_its_own_tree(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[tuple[list[str], dict[str, object]]] = []

    def run(cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        calls.append((cmd, kwargs))
        out = 'a log line\n[["id-1", 7, "redacted"], ["id-2", 9, "gone"]]\n'
        return subprocess.CompletedProcess(cmd, 0, stdout=out, stderr="")

    monkeypatch.setattr(gate.subprocess, "run", run)
    server = gate.PgServer("base", tmp_path, 18123, tmp_path, "postgres://loom@127.0.0.1/loom")
    point = datetime(2030, 1, 2, 3, 4, 5, tzinfo=UTC)
    assert server.replay(point) == {("id-1", 7): "redacted", ("id-2", 9): "gone"}
    [(cmd, kwargs)] = calls
    assert cmd[2:] == [gate.REPLAY, point.isoformat()]
    assert kwargs["cwd"] == tmp_path
    env = kwargs["env"]
    assert isinstance(env, dict) and env["LOOM_STORAGE_AUTHORITY"] == "postgres"


def test_the_backup_restores_in_place_and_goes_however_the_check_ends(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    statements: list[str] = []
    monkeypatch.setattr(gate, "sql", lambda _port, query, _params=None: statements.append(query))
    monkeypatch.setattr(gate, "mint", lambda *_args, **_kwargs: "token")
    server = gate.PgServer("base", tmp_path, 18123, tmp_path, "postgres://loom@127.0.0.1/loom")
    scenario = gate.Scenario(server, server, 18123, server.pg_dsn)
    with pytest.raises(RuntimeError), scenario.backup("ns") as restore:
        restore()
        raise RuntimeError("a check raised")
    verbs = [" ".join(s.split()[:3]) for s in statements]
    assert verbs == [
        "CREATE DATABASE IF",
        "CREATE TABLE mixed_gate.memory",
        "CREATE TABLE mixed_gate.memory_versions",
        "DELETE FROM loom.memory",
        "INSERT INTO loom.memory",
        "DELETE FROM loom.memory_versions",
        "INSERT INTO loom.memory_versions",
        "DROP DATABASE mixed_gate",
    ]


def test_a_step_in_a_builds_tree_that_fails_or_hangs_is_named(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def hang(cmd: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
        raise subprocess.TimeoutExpired(cmd, 300)

    def fail(cmd: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="no registry")

    server = gate.PgServer("base", tmp_path, 18123, tmp_path, "postgres://loom@127.0.0.1/loom")
    monkeypatch.setattr(gate.subprocess, "run", hang)
    with pytest.raises(AssertionError, match="base replay did not end in 300 s"):
        server.replay(datetime(2030, 1, 2, tzinfo=UTC))
    monkeypatch.setattr(gate.subprocess, "run", fail)
    with pytest.raises(AssertionError, match="base census: no registry"):
        server.census("org", "namespace", "ns")


def test_a_leaked_text_is_named_by_its_table_and_version(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    found = {"memory": "", "memory_versions": "id-1\t2\nid-2\t1\n"}

    def sql(_port: int, query: str, _params: object = None) -> str:
        return found[query.split("FROM loom.")[1].split()[0]]

    monkeypatch.setattr(gate, "sql", sql)
    monkeypatch.setattr(gate, "mint", lambda *_args, **_kwargs: "token")
    server = gate.PgServer("base", tmp_path, 18123, tmp_path, "postgres://loom@127.0.0.1/loom")
    scenario = gate.Scenario(server, server, 18123, server.pg_dsn)
    assert scenario.leaked("ns") == {("memory_versions", "id-1", 2), ("memory_versions", "id-2", 1)}

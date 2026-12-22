"""`loom backup run` and `loom backup restore` (`server/cli/backup.py`) over a fake client,
and the governance journal's key retirement after a run
(`server/core/governance_journal_keys.py`): which base a backup takes, when a run refuses,
waits, takes a backup once more or fails, what its completed row holds, and what a restore
refuses and runs in which order. The `backups` gauges' probe and the doctor line read the
same rows."""

from __future__ import annotations

import argparse
import asyncio
import getpass
import hashlib
import json
import re
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest

from server.cli import backup, doctor
from server.core import backup_points, instances, patch_parts, pg
from server.core.backup_groups import backup_path, parse_path
from server.core.backup_points import Attempt, PointRow
from server.core.ch_names import database
from server.core.governance_journal_keys import retirable, retire_data_keys
from server.core.patch_parts import Unfolded
from server.core.paths import MIGRATIONS_DIR
from server.core.retention_stamps import EPOCH
from server.core.schema.journal import migration_number
from server.knowledge.app import connected_restore
from server.observability import otel_probes
from server.settings import settings
from tests.fixtures.governance import MemoryJournalStore

NOW = datetime(2026, 6, 1, 12, 0)
HEAD = max(n for f in MIGRATIONS_DIR.glob("*.sql") if (n := migration_number(f.name)) is not None)
ENGINES = {
    "loom.backup_points": "MergeTree",
    "loom.memory": "ReplicatedMergeTree",
    "loom.memory_versions": "MergeTree",
    "loom.documents": "MergeTree",
}
PATCH = ("loom.memory", "patch-1f2e-202606_1_1_0")


class _CH:
    """Answers the system tables a run and a restore read, by a marker in the SQL, and
    records each statement sent. A BACKUP or RESTORE ends at its first poll with
    `ends[kind]`."""

    def __init__(self) -> None:
        self.sent: list[str] = []
        self.reads: list[str] = []
        self.mutations: list[dict[str, Any]] = []
        self.concurrent: str | None = None  # allow_concurrent_backups; None: no such setting
        self.busy = 0  # backups and restores system.backups shows running
        self.ends = {"BACKUP": ("BACKUP_CREATED", ""), "RESTORE": ("RESTORED", "")}
        self.ops: dict[str, tuple[str, str]] = {}
        self.tables: int | None = 0  # tables of the target database; None: no database
        self.views: list[str] = []

    async def execute(self, sql: str, params: Any = None, settings: Any = None) -> None:
        self.sent.append(sql)
        if m := re.search(r"SETTINGS id = '([^']+)'", sql):
            self.ops[m[1]] = self.ends[sql.split()[0]]

    async def query_all(self, sql: str, params: Any = None, settings: Any = None) -> list[Any]:
        self.reads.append(sql)
        if "FROM system.mutations" in sql:
            return list(self.mutations)
        if "FROM system.view_refreshes" in sql:
            return [{"view": v} for v in self.views]
        return []

    async def query_one(self, sql: str, params: Any = None, settings: Any = None) -> Any:
        self.reads.append(sql)
        if "allow_concurrent_backups" in sql:
            return {"n": int(self.concurrent is not None), "v": self.concurrent or ""}
        if "'CREATING_BACKUP', 'RESTORING'" in sql:
            return {"n": self.busy}
        if "FROM system.backups WHERE id" in sql:
            status, error = self.ops[params["id"]]
            return {"status": status, "error": error, "total_size": 4096}
        if "FROM system.tables" in sql:
            if self.tables is None:
                raise RuntimeError("Code: 81. DB::Exception: Database loom does not exist")
            return {"n": self.tables}
        if "FROM system.databases" in sql:
            return {"engine": "Atomic"}
        if "status = 'Running'" in sql:
            return {"n": 0}
        return None


class _World:
    """The backup record, the patch parts and the server clock a run reads."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.ch = _CH()
        self.rows: list[PointRow] = []
        self.running: list[Attempt] = []
        self.completed: list[Attempt] = []
        self.unfolded: list[list[Unfolded]] = []  # one list per read, then none
        self.patched: dict[str, list[str]] = {}
        self.probes: dict[str, list[int]] = {}  # differing parts per probe, then 0
        self.folds: list[tuple[str, str]] = []
        self.updating: list[list[str]] = []  # tables updating per read, then none
        self.written: list[list[tuple[str, str]]] = []  # patch parts per read, then none
        self.clock = NOW
        monkeypatch.setattr(settings, "backup_destination", "disk:backups")
        monkeypatch.setattr(backup, "POLL_S", 0.0)
        monkeypatch.setattr(backup, "WAIT_S", 0.0)
        monkeypatch.setattr(backup, "_server_now", self.server_now)
        monkeypatch.setattr(backup, "_existing_tables", self.existing_tables)
        monkeypatch.setattr(backup_points, "record", self.record)
        monkeypatch.setattr(backup_points, "open_running", self.open_running)
        monkeypatch.setattr(backup_points, "attempts", self.attempts)
        monkeypatch.setattr(backup_points, "migration_head", self.migration_head)
        monkeypatch.setattr(patch_parts, "unfolded", self.read_unfolded)
        monkeypatch.setattr(patch_parts, "patched_partitions", self.patched_partitions)
        monkeypatch.setattr(patch_parts, "probe", self.probe)
        monkeypatch.setattr(patch_parts, "fold", self.fold)
        monkeypatch.setattr(patch_parts, "updates_running", self.updates_running)
        monkeypatch.setattr(patch_parts, "flush_part_log", self.flush_part_log)
        monkeypatch.setattr(patch_parts, "patches_written_since", self.patches_written_since)

    async def server_now(self, ch: Any) -> datetime:
        now, self.clock = self.clock, self.clock + timedelta(seconds=1)
        return now

    async def existing_tables(self, ch: Any) -> dict[str, str]:
        return dict(ENGINES)

    async def record(self, row: PointRow, *, ch: Any = None) -> None:
        self.rows.append(row)
        self.ch.sent.append(f"record {row.status} {row.table_group}")

    async def open_running(self, *, ch: Any = None) -> list[Attempt]:
        return list(self.running)

    async def attempts(self, group: str, status: str, *, ch: Any = None) -> list[Attempt]:
        return [a for a in self.completed if a.table_group == group and a.status == status]

    async def migration_head(self, ch: Any = None) -> int:
        return HEAD

    async def read_unfolded(self, ch: Any = None) -> list[Unfolded]:
        return self.unfolded.pop(0) if self.unfolded else []

    async def patched_partitions(self, table: str, *, ch: Any = None) -> list[str]:
        return list(self.patched.get(table, []))

    async def probe(self, table: str, partition_ids: list[str], *, ch: Any = None) -> int:
        left = self.probes.get(table, [])
        return left.pop(0) if left else 0

    async def fold(self, table: str, partition_id: str, *, wait: bool, ch: Any = None) -> None:
        assert wait
        self.folds.append((table, partition_id))

    async def updates_running(self, tables: Any, *, ch: Any = None) -> list[str]:
        return self.updating.pop(0) if self.updating else []

    async def flush_part_log(self, ch: Any = None) -> None:
        self.ch.sent.append("flush part_log")

    async def patches_written_since(
        self, tables: Any, since: datetime, *, ch: Any = None
    ) -> list[tuple[str, str]]:
        return self.written.pop(0) if self.written else []

    def run(self, group: str = "memory", *, full: bool = False) -> backup.Outcome:
        return asyncio.run(backup.run_group(group, full=full, quiet=False, ch=self.ch))

    def backups(self) -> list[str]:
        return [s for s in self.ch.sent if s.startswith("BACKUP ")]


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> _World:
    return _World(monkeypatch)


def _digest(path: str) -> str:
    return hashlib.sha256(f"disk:backups:{path}".encode()).hexdigest()


def _full(point: datetime, group: str = "memory") -> Attempt:
    path = backup_path(group, point, HEAD, None, retake=False)  # type: ignore[arg-type]
    return Attempt(group, point, "completed", EPOCH, _digest(path), {"path": path})  # type: ignore[arg-type]


def _errors(world: _World) -> list[str]:
    return [r.detail.get("error", "") for r in world.rows if r.status == "failed"]


# -- run --------------------------------------------------------------------------------------


def test_a_completed_backup_records_its_point_base_digest_and_detail(
    world: _World, capsys: pytest.CaptureFixture[str]
) -> None:
    base = _full(NOW - timedelta(days=2))
    world.completed = [base]
    out = world.run()
    assert (out.status, out.code) == ("completed", 0)
    running, done = world.rows
    assert (running.status, done.status) == ("running", "completed")
    assert running.point == done.point == done.started_at == out.point
    assert done.finished_at > done.point
    assert out.path == backup_path("memory", out.point, HEAD, None, retake=False)
    assert done.base_point == base.point
    assert done.destination_digest == _digest(out.path)
    assert done.actor == f"cli:{getpass.getuser()}"
    assert done.detail["schema_head"] == HEAD
    assert done.detail["tables"] == ["loom.memory", "loom.memory_versions"]
    assert done.detail["path"] == out.path and done.detail["bytes"] == 4096
    assert done.detail["retaken"] is False and done.detail["in_flight_since"] is None
    (statement,) = world.backups()
    assert statement.startswith(
        f"BACKUP TABLE loom.memory, TABLE loom.memory_versions TO Disk('backups', '{out.path}/')"
    )
    assert f"base_backup = Disk('backups', '{base.detail['path']}/')" in statement
    # Only the replicated table is synced from its replicas, before the backup.
    syncs = [s for s in world.ch.sent if s.startswith("SYSTEM SYNC REPLICA")]
    assert syncs == ["SYSTEM SYNC REPLICA loom.memory LIGHTWEIGHT"]
    assert world.ch.sent.index(syncs[0]) < world.ch.sent.index(statement)
    printed = capsys.readouterr().out
    assert f"incremental on {backup._iso(base.point)}" in printed
    assert f"restore: loom backup restore --from memory={out.path}" in printed


def test_the_base_is_the_newest_full_backup_within_seven_days_at_this_destination(
    world: _World,
) -> None:
    full = _full(NOW - timedelta(days=1))
    later = replace(_full(NOW - timedelta(hours=1)), base_point=full.point)

    def base() -> Attempt | None:
        return asyncio.run(backup._base("memory", NOW, world.ch))

    world.completed = [later, full]
    assert base() == full
    # A full backup taken to another destination is no base.
    world.completed = [later, replace(full, destination_digest="0" * 64)]
    assert base() is None
    # Nor is one older than seven days: the run takes a full one.
    world.completed = [_full(NOW - timedelta(days=8))]
    assert base() is None


def test_full_takes_a_backup_with_no_base(world: _World) -> None:
    world.completed = [_full(NOW - timedelta(days=1))]
    out = world.run(full=True)
    (statement,) = world.backups()
    assert "base_backup" not in statement
    assert out.status == "completed" and world.rows[-1].base_point == EPOCH


def test_a_running_backup_of_the_group_refuses_and_a_stale_one_is_recorded_failed(
    world: _World, capsys: pytest.CaptureFixture[str]
) -> None:
    world.running = [Attempt("memory", NOW - timedelta(hours=1), "running", EPOCH, "", {})]
    out = world.run()
    assert (out.status, out.code) == ("refused", 2)
    assert world.rows == [] and world.backups() == []
    assert "a backup of memory started at 2026-06-01T11:00:00.000Z is running" in (
        capsys.readouterr().err
    )

    stale = Attempt("memory", NOW - timedelta(hours=13), "running", EPOCH, "", {"tables": []})
    other = Attempt("governance", NOW - timedelta(hours=1), "running", EPOCH, "", {})
    world.running = [stale, other]
    out = world.run()
    assert out.status == "completed"
    first = world.rows[0]
    assert (first.status, first.table_group, first.point) == ("failed", "memory", stale.point)
    assert first.detail == {"tables": [], "error": "stale: no end recorded"}
    assert all(r.table_group == "memory" for r in world.rows)


def test_a_part_that_still_differs_after_three_folds_fails_the_run(
    world: _World, capsys: pytest.CaptureFixture[str]
) -> None:
    # The mutation log shows the fold done after the first round; the part is folded again
    # while it still differs.
    world.unfolded = [[Unfolded("loom.memory", "202606", 10, NOW), Unfolded("loom.x", "1", 1, NOW)]]
    world.patched = {"loom.memory": ["202606"]}
    world.probes = {"loom.memory": [2, 2, 2]}
    out = world.run()
    assert (out.status, out.code) == ("failed", 1)
    assert world.folds == [("loom.memory", "202606")] * 3
    running, failed = world.rows
    assert (running.status, failed.status, failed.point) == ("running", "failed", running.point)
    assert _errors(world) == ["loom.memory: 2 parts still differ after 3 folds"]
    assert world.backups() == []
    assert "memory: loom.memory: 2 parts still differ" in capsys.readouterr().err


def test_a_part_that_reads_the_same_after_a_second_fold_is_backed_up(world: _World) -> None:
    world.unfolded = [[Unfolded("loom.memory", "202606", 10, NOW)]]
    world.patched = {"loom.memory": ["202606"]}
    world.probes = {"loom.memory": [1]}
    assert world.run().status == "completed"
    assert world.folds == [("loom.memory", "202606")] * 2


def test_a_mutation_in_flight_names_its_start_in_the_path_and_does_not_block(
    world: _World, capsys: pytest.CaptureFixture[str]
) -> None:
    since = NOW - timedelta(minutes=5)
    world.ch.mutations = [{"table": "memory", "mutation_id": "0000000007", "create_time": since}]
    out = world.run()
    assert out.status == "completed"
    assert out.path.endswith("-i20260601T115500000Z")
    assert parse_path(out.path).replay_from == since
    detail = world.rows[-1].detail
    assert detail["in_flight_since"] == "2026-06-01T11:55:00.000Z"
    assert detail["mutations_in_flight"] == [
        {
            "table": "loom.memory",
            "mutation_id": "0000000007",
            "create_time": detail["in_flight_since"],
        }
    ]
    # A fold changes no value a read returns: it is no mutation in flight.
    (read,) = [s for s in world.ch.reads if "FROM system.mutations" in s]
    assert "position(command, 'APPLY PATCHES') = 0" in read
    assert "mutations in flight since 2026-06-01T11:55:00.000Z" in capsys.readouterr().out


def test_a_lightweight_update_running_past_the_wait_fails_the_run(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    world.updating = [["loom.memory"]]
    out = world.run()
    assert out.status == "failed" and world.backups() == []
    assert _errors(world) == ["a lightweight update is running on loom.memory"]

    # One that ends within the wait lets the backup go on.
    monkeypatch.setattr(backup, "WAIT_S", 60.0)
    world.rows.clear()
    world.updating = [["loom.memory"], ["loom.memory"]]
    assert world.run().status == "completed"
    assert world.updating == []


@pytest.mark.parametrize(
    ("concurrent", "status"), [("0", "failed"), ("1", "completed"), (None, "completed")]
)
def test_a_server_that_takes_one_backup_at_a_time_waits_for_the_other(
    world: _World, concurrent: str | None, status: str
) -> None:
    world.ch.concurrent = concurrent
    world.ch.busy = 1
    out = world.run()
    assert out.status == status
    if status == "failed":
        assert _errors(world) == ["another backup or restore is running"]
        assert world.backups() == []


def test_a_patch_part_written_during_the_backup_takes_it_once_more(world: _World) -> None:
    world.written = [[PATCH], []]
    out = world.run()
    assert (out.status, out.code) == ("completed", 0)
    assert out.path.endswith("-r1") and parse_path(out.path).retake
    seen = [(r.status, r.detail["retaken"]) for r in world.rows]
    assert seen == [("running", False), ("failed", False), ("running", True), ("completed", True)]
    assert world.rows[0].point < world.rows[2].point == out.point
    reason = f"patch part {PATCH[1]} on loom.memory written during the backup"
    assert _errors(world) == [f"{reason}; taking it again"]
    # The part log is read only after each backup ended.
    first, second = world.backups()
    sent = world.ch.sent
    assert sent.index(first) < sent.index("flush part_log") < sent.index(second)

    # A second one fails the run.
    world.rows.clear()
    world.written = [[PATCH], [PATCH]]
    out = world.run()
    assert (out.status, out.code) == ("failed", 1)
    assert _errors(world)[-1] == reason


def test_a_failed_backup_and_an_unexpected_error_each_record_the_end(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    world.ch.ends["BACKUP"] = (
        "BACKUP_FAILED",
        "Code: 243. DB::Exception: Cannot reserve 1.00 MiB, not enough space. "
        "(NOT_ENOUGH_SPACE), Stack trace (when copying this message, always include it):",
    )
    out = world.run()
    assert (out.status, out.code) == ("failed", 1)
    assert _errors(world) == [
        "Code: 243. DB::Exception: Cannot reserve 1.00 MiB, not enough space. (NOT_ENOUGH_SPACE)"
    ]

    async def down(ch: Any = None) -> list[Unfolded]:
        raise ConnectionError("Code: 210. Connection refused")

    world.rows.clear()
    monkeypatch.setattr(patch_parts, "unfolded", down)
    out = world.run()
    assert (out.status, out.code) == ("failed", 1)
    assert [r.status for r in world.rows] == ["running", "failed"]
    assert _errors(world) == ["ConnectionError: Code: 210. Connection refused"]


def test_the_run_exits_nonzero_and_keeps_the_keys_unless_every_group_completed(
    world: _World, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    retired: list[bool] = []

    async def retire(ch: Any, *, quiet: bool) -> None:
        retired.append(quiet)

    async def present(ch: Any) -> str:
        return ""

    monkeypatch.setattr(backup, "_retire_keys", retire)
    monkeypatch.setattr(backup, "_destination_missing", present)
    monkeypatch.setattr(backup, "run_connected", lambda go, **_: asyncio.run(go(world.ch)))
    args = argparse.Namespace(groups=["governance", "memory", "governance"], full=False, json=True)
    # The governance run reads no update; the memory run reads one past the wait.
    world.updating = [[], ["loom.memory"]]
    assert backup._cmd_run(args) == 1
    lines = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    assert [(o["group"], o["status"]) for o in lines] == [
        ("governance", "completed"),
        ("memory", "failed"),
    ]
    assert lines[0]["path"].startswith("governance/") and lines[1]["path"] == ""
    assert retired == []

    assert backup._cmd_run(args) == 0
    assert retired == [True]


def test_no_destination_refuses_before_connecting(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(settings, "backup_destination", "")
    monkeypatch.setattr(backup, "run_connected", _never)
    args = argparse.Namespace(groups=["memory"], full=False, json=False)
    assert backup._cmd_run(args) == 2
    assert "LOOM_BACKUP_DESTINATION is not set" in capsys.readouterr().err


# -- journal keys ---------------------------------------------------------------------------


def test_a_month_is_retired_once_it_ended_before_the_replay_start_less_the_margins() -> None:
    margin = timedelta(minutes=10)
    periods = ["2026-04", "2026-05", "2026-06"]
    # May ended at 2026-06-01 00:00: the start less the margin and the hour of slack.
    assert retirable(periods, datetime(2026, 6, 1, 1, 10), margin) == ["2026-04", "2026-05"]
    assert retirable(periods, datetime(2026, 6, 1, 1, 9, 59), margin) == ["2026-04"]
    assert retirable(["2025-12"], datetime(2026, 1, 1, 1, 10), margin) == ["2025-12"]


def test_the_keys_no_restorable_backup_needs_are_destroyed_and_none_without_one(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = MemoryJournalStore()
    for period in ("2026-03", "2026-04", "2026-05"):
        store.objects[f"keys/data/{period}"] = b"sealed"
    starts: list[datetime | None] = [None]
    asked: list[int] = []

    async def oldest(lock_days: int, *, ch: Any = None) -> datetime | None:
        asked.append(lock_days)
        return starts[0]

    monkeypatch.setattr(backup_points, "oldest_replay_start", oldest)

    def retire(now: datetime) -> list[str]:
        return asyncio.run(
            retire_data_keys(store, ch=None, now=now, margin=timedelta(minutes=10))  # type: ignore[arg-type]
        )

    assert retire(datetime(2026, 6, 10, tzinfo=UTC)) == []
    assert asyncio.run(store.data_key_periods()) == ["2026-03", "2026-04", "2026-05"]
    starts[0] = datetime(2026, 5, 2, 12)
    assert retire(datetime(2026, 6, 10, tzinfo=UTC)) == ["2026-03", "2026-04"]
    assert asyncio.run(store.data_key_periods()) == ["2026-05"]
    assert asked == [settings.governance_journal_object_lock_days] * 2


# -- restore --------------------------------------------------------------------------------


def _path(group: str, minutes: int, *, since: int | None = None, head: int = HEAD) -> str:
    point = NOW - timedelta(minutes=minutes)
    in_flight = NOW - timedelta(minutes=since) if since is not None else None
    return backup_path(group, point, head, in_flight, retake=False)  # type: ignore[arg-type]


def _never(*args: Any, **kwargs: Any) -> Any:
    raise AssertionError("not reached")


@pytest.fixture
def offline(world: _World, monkeypatch: pytest.MonkeyPatch) -> _World:
    """A restore whose ClickHouse steps run on the fake client; each migrate is recorded
    among the statements."""

    async def no_refusal(ch: Any) -> str:
        return ""

    async def no_beat(ch: Any, *, all_deployments: bool = False) -> list[Any]:
        return []

    def migrate(target: int | None) -> int:
        world.ch.sent.append(f"migrate {target}")
        return 0

    monkeypatch.setattr(connected_restore, "offline_refusal", no_refusal)
    monkeypatch.setattr(instances, "read_live", no_beat)
    monkeypatch.setattr(backup, "_migrate", migrate)
    monkeypatch.setattr(backup, "_run_step", lambda step: asyncio.run(step(world.ch)))
    return world


@pytest.mark.parametrize(
    ("pairs", "says"),
    [
        (
            [("memory", _path("memory", 5)), ("content", _path("content", 600, head=HEAD - 1))],
            f"carry migration heads {HEAD - 1} (content) and {HEAD} (memory)",
        ),
        ([("memory", _path("content", 5))], "the path holds a content backup"),
        ([("memory", _path("memory", 5)), ("memory", _path("memory", 35))], "names memory twice"),
        ([("memory", "memory/latest")], "memory/latest is not a path loom backup run wrote"),
        (
            [("memory", _path("memory", 5, head=HEAD + 1))],
            f"newer than this build's {HEAD}: restore with a Loom build",
        ),
    ],
)
def test_a_restore_refuses_paths_it_cannot_restore_together(
    offline: _World, capsys: pytest.CaptureFixture[str], pairs: list[Any], says: str
) -> None:
    assert backup.restore_groups(pairs, apply=True) == 2
    assert says in capsys.readouterr().err
    assert offline.ch.sent == []


def test_a_restore_migrates_to_the_head_restores_each_group_then_migrates_on(
    offline: _World, capsys: pytest.CaptureFixture[str]
) -> None:
    ch = offline.ch
    ch.views = ["usage_rollup"]
    ch.tables = None  # the database does not exist yet
    # The governance group brings back the row of the backup that was running.
    offline.running = [Attempt("memory", NOW - timedelta(minutes=5), "running", EPOCH, "", {})]
    governance, memory = _path("governance", 10), _path("memory", 5, since=20)
    code = backup.restore_groups([("governance", governance), ("memory", memory)], apply=True)
    assert code == 0
    assert [s.split(" SETTINGS")[0] for s in ch.sent] == [
        f"migrate {HEAD}",
        "SYSTEM PAUSE VIEW loom.usage_rollup",
        "TRUNCATE TABLE loom.backup_points",
        f"RESTORE TABLE loom.backup_points FROM Disk('backups', '{governance}/')",
        "record failed memory",
        "TRUNCATE TABLE loom.memory",
        "TRUNCATE TABLE loom.memory_versions",
        f"RESTORE TABLE loom.memory, TABLE loom.memory_versions FROM Disk('backups', '{memory}/')",
        "SYSTEM START VIEW loom.usage_rollup",
        "migrate None",
    ]
    assert all("enable_quantized_codec = 1 ASYNC" in s for s in ch.sent if s.startswith("RESTORE"))
    (restored,) = offline.rows
    assert restored.point == NOW - timedelta(minutes=5)
    assert restored.detail == {"error": "restored copy"}
    out = capsys.readouterr().out
    # The replay starts at the oldest of the points and the mutations in flight.
    assert (
        "next: loom restore-cleanup, then issue again the deletes, refusals and erasures made "
        "after 2026-06-01T11:40:00.000Z"
    ) in out
    assert "memory: mutations were in flight from 2026-06-01T11:40:00.000Z" in out


def test_a_restore_refuses_a_database_that_holds_a_table(
    offline: _World, capsys: pytest.CaptureFixture[str]
) -> None:
    offline.ch.tables = 3
    assert backup.restore_groups([("memory", _path("memory", 5))], apply=True) == 2
    assert f"{database()} already holds 3 tables: a restore goes into a fresh database" in (
        capsys.readouterr().err
    )
    assert offline.ch.sent == []


def test_a_backup_from_another_database_names_the_setting_to_change(
    offline: _World, capsys: pytest.CaptureFixture[str]
) -> None:
    offline.ch.ends["RESTORE"] = (
        "RESTORE_FAILED",
        "Code: 605. DB::Exception: Table acme.memory not found in backup. "
        "(BACKUP_ENTRY_NOT_FOUND), Stack trace (when copying this message, always include it):",
    )
    assert backup.restore_groups([("memory", _path("memory", 5))], apply=True) == 1
    err = capsys.readouterr().err
    assert "memory: the backup holds no table acme.memory: set LOOM_CH_DATABASE" in err
    assert "migrate None" not in offline.ch.sent


def test_the_dry_run_prints_the_plan_and_connects_to_nothing(
    world: _World, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(backup, "_run_step", _never)
    monkeypatch.setattr(backup, "_migrate", _never)
    monkeypatch.setattr(pg, "enabled", lambda: True)
    governance, memory = _path("governance", 5, since=10), _path("memory", 5)
    assert backup.restore_groups([("governance", governance), ("memory", memory)], apply=False) == 0
    assert capsys.readouterr().out.splitlines() == [
        f"would run: loom migrate --target {HEAD}",
        "would stop every refreshable view of the database and wait for its refreshes",
        f"would empty the governance tables, then RESTORE them FROM Disk('backups', '{governance}/')",
        f"would empty the memory tables, then RESTORE them FROM Disk('backups', '{memory}/')",
        "would start the views again",
        "next: loom reconcile --restored clickhouse --point 2026-06-01T11:50:00.000Z",
        "  governance: mutations were in flight from 2026-06-01T11:50:00.000Z; the replay starts "
        "there",
        "would run: loom migrate",
    ]


def test_a_restore_refuses_to_run_inside_an_event_loop(world: _World) -> None:
    async def inside() -> int:
        return backup.restore_groups([("memory", _path("memory", 5))], apply=False)

    with pytest.raises(RuntimeError, match="no event loop running"):
        asyncio.run(inside())


# -- readers of the record ------------------------------------------------------------------


def _restorable_rows(now: datetime, content_age: timedelta) -> list[dict[str, Any]]:
    ages = {"governance": timedelta(minutes=10), "memory": timedelta(minutes=10)}
    ages["content"] = content_age
    return [
        {"table_group": g, "head": HEAD, "completed": 1, "newest": now - a, "oldest": now - a}
        for g, a in ages.items()
    ]


def test_the_gauges_probe_reads_each_groups_age_and_recovery_point(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = datetime.now(UTC).replace(tzinfo=None)
    rows = _restorable_rows(now, timedelta(hours=3))
    columns = list(rows[0])
    result = SimpleNamespace(
        column_names=columns, result_rows=[[r[c] for c in columns] for r in rows]
    )
    sql: list[str] = []
    client = SimpleNamespace(query=lambda q: sql.append(q) or result)
    monkeypatch.setattr(otel_probes, "_probe_client", lambda: client)
    series = otel_probes._probe_backups()
    assert sql == [backup_points.RESTORABLE_SQL]
    ages = {labels["table_group"]: v for v, labels in series["backup_point_age_seconds"]}
    assert set(ages) == {"governance", "memory", "content"}
    assert 600 <= ages["memory"] < 660 and 10_800 <= ages["content"] < 10_860
    points = {labels["table_group"]: v for v, labels in series["backup_recovery_point_seconds"]}
    assert points == {"governance": 3600, "memory": 3600, "content": 86_400}


def test_the_doctor_line_grades_the_restorable_set(monkeypatch: pytest.MonkeyPatch) -> None:
    now = datetime.now(UTC).replace(tzinfo=None)
    answers: list[Any] = []

    def query(settings: Any, sql: str, params: Any) -> list[dict[str, Any]]:
        assert sql.endswith(" FORMAT JSONEachRow")
        answer = answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer

    def as_json(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
        # JSONEachRow quotes 64-bit integers and writes times as text.
        return [
            {
                **r,
                "head": str(r["head"]),
                "completed": str(r["completed"]),
                "newest": f"{r['newest']:%Y-%m-%d %H:%M:%S.%f}"[:-3],
                "oldest": f"{r['oldest']:%Y-%m-%d %H:%M:%S.%f}"[:-3],
            }
            for r in rows
        ]

    monkeypatch.setattr(doctor, "_doctor_ch_query", query)
    answers[:] = [
        as_json(_restorable_rows(now, timedelta(hours=3))),
        as_json(_restorable_rows(now, timedelta(hours=30))),
        [],
        RuntimeError("HTTP 404: Table loom.backup_points does not exist"),
    ]
    name, grade, text = doctor._doctor_backups_check(settings)
    assert (name, grade) == ("backups", doctor.PASS)
    assert text.startswith(f"restorable at migration head {HEAD}: governance 10m ago")
    _, grade, text = doctor._doctor_backups_check(settings)
    assert grade == doctor.FAIL and "past the recovery point: content" in text
    assert "loom backup run --group <group>" in text
    _, grade, text = doctor._doctor_backups_check(settings)
    assert grade == doctor.WARN and text.startswith("none recorded (recovery target not met)")
    _, grade, text = doctor._doctor_backups_check(settings)
    assert grade == doctor.WARN and text.startswith("could not read loom.backup_points")

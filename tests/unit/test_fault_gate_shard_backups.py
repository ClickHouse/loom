"""I5 on content shards (scripts/gates/testsupport/fault_gate/shard_backups.py): a failed
backup, none complete within the wait, and a shard or a store that cannot be read each fail
the gate; a shard with a complete backup and no failed one passes."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Callable, Mapping
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest

from scripts.gates.testsupport.fault_gate import cold_reads, oracle, shard_backups
from scripts.gates.testsupport.fault_gate.deployment import (
    SHARDS,
    ContentDeployment,
    Deployment,
    GateError,
)
from scripts.gates.testsupport.fault_gate.faults import Runner
from scripts.gates.testsupport.fault_gate.oracle import Report, Violation
from scripts.gates.testsupport.fault_gate.shard_backups import ShardBackups, judge
from scripts.gates.testsupport.fault_gate.workload import Workload
from server.core import content_backups as backups
from server.core import content_directory
from server.knowledge.app import content_backups
from server.knowledge.store import content_backups as store
from server.settings import settings
from server.workers import pass_context

FIRST, SECOND = (
    backups.backup_name(datetime(2030, 1, 1, hour, tzinfo=UTC), full=hour == 1) for hour in (1, 4)
)
HEALTHY = [ShardBackups(s, complete=True) for s in SHARDS]


def _violations(found: list[ShardBackups]) -> list[str]:
    report = Report()
    judge(SHARDS, found, report)
    return [str(v) for v in report.violations]


def test_shards_with_a_complete_backup_and_no_failed_one_pass() -> None:
    assert _violations(HEALTHY) == []


@pytest.mark.parametrize(
    ("bad", "said"),
    [
        (ShardBackups("dedicated", failed=("b1 BACKUP_FAILED: 403",)), "failed: b1 BACKUP_FAILED"),
        # A later backup that completed does not hide the one that failed.
        (ShardBackups("dedicated", True, ("b1 BACKUP_FAILED: 403",)), "failed: b1 BACKUP_FAILED"),
        (ShardBackups("dedicated", unread="NoCredentialsError: none"), "not read: NoCredentials"),
        (ShardBackups("dedicated"), "none is complete"),
        (
            ShardBackups("dedicated", look_error="ConnectionError: reset"),
            "none is complete, its look failed: ConnectionError: reset",
        ),
        (None, "none is complete"),
    ],
    ids=["failed", "failed, then complete", "not read", "missing", "look failed", "left out"],
)
def test_a_failed_a_missing_and_an_unread_backup_is_one_violation(
    bad: ShardBackups | None, said: str
) -> None:
    (line,) = _violations([*HEALTHY[:2], *([bad] if bad else [])])
    assert line.startswith(f"I5 backups of dedicated: {said}")


class _Store:
    """Two shards' stores: the backups each lists, one more a read, and those that failed."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.complete_after = {1: 0, 2: 0}  # shard -> its reads before a backup is complete
        self.failed: dict[int, list[dict[str, str]]] = {1: [], 2: []}
        self.first = False  # each shard lists the complete backup of an earlier look too
        self.error: Exception | None = None
        self.reads = {1: 0, 2: 0}
        self.running_for = {1: 0, 2: 0}  # shard -> its reads that find a backup running
        self.raises: Exception | None = None  # what a look as a whole raises
        self.hangs = False  # a look never ends
        self.stuck = 0  # the shard whose store never answers
        self.looks = 0
        self.turned_away: list[content_backups.Result] = []  # what the first looks answer
        self.noted: list[tuple[Exception, str]] = []  # what each look notes on its pass
        self.every: list[int] = []  # content_backup_hours at each look
        monkeypatch.setattr(settings, "content_backup_destination", "http://s3:5000/bucket")
        monkeypatch.setattr(settings, "content_backup_hours", 24)
        monkeypatch.setattr(settings, "cell_number", 1)
        monkeypatch.setattr(shard_backups, "_POLL_S", 0.0)
        monkeypatch.setattr(content_backups, "run", self.run)
        monkeypatch.setattr(store, "listed", self.listed)
        monkeypatch.setattr(store, "running", self.running)
        monkeypatch.setattr(content_directory, "writer_client", self.client)

    async def run(self) -> content_backups.Result:
        self.looks += 1
        if self.raises is not None:
            raise self.raises
        if self.hangs:
            await asyncio.sleep(30)
        self.every.append(settings.content_backup_hours)
        for e, what in self.noted:
            pass_context.note_failure(e, what)
        return self.turned_away.pop(0) if self.turned_away else content_backups.Result()

    async def listed(self, _dest: Any, path: str) -> list[Any]:
        assert self.looks and not self.turned_away, (
            "a shard is read once the look that starts its backup is done"
        )
        shard = int(path.rsplit("/", 1)[1])
        if shard == self.stuck:
            await asyncio.sleep(30)
        if self.error is not None and shard == 2:
            raise self.error
        self.reads[shard] += 1
        done = self.reads[shard] > self.complete_after[shard]
        return [
            SimpleNamespace(name=FIRST, complete=self.first),
            SimpleNamespace(name=SECOND, complete=done),
        ]

    async def running(self, _client: Any, under: str) -> set[str]:
        shard = int(under.rstrip("/").rsplit("/", 1)[1])
        return {SECOND} if self.reads[shard] < self.running_for[shard] else set()

    async def client(self, shard: int) -> Any:
        async def query_all(_sql: str, params: Mapping[str, str]) -> list[dict[str, str]]:
            assert params == {"under": "http://s3:5000/bucket/"}
            return self.failed[shard]

        return SimpleNamespace(query_all=query_all)


async def _look(over: Mapping[str, str] | None = None) -> dict[str, ShardBackups]:
    found = await shard_backups.look({"pooled-1": 1, "pooled-2": 2}, over or {})
    return {f.shard: f for f in shard_backups.loaded(json.loads(json.dumps(found)))}


async def test_a_running_backup_is_waited_for(monkeypatch: pytest.MonkeyPatch) -> None:
    world = _Store(monkeypatch)
    world.complete_after[2] = 3
    found = await _look()
    assert found["pooled-2"] == ShardBackups("pooled-2", complete=True, newest=SECOND)
    assert world.reads == {1: 1, 2: 4}


async def test_a_failed_backup_ends_the_wait(monkeypatch: pytest.MonkeyPatch) -> None:
    world = _Store(monkeypatch)
    world.complete_after[2] = 10**9
    world.failed[2] = [{"name": "S3('b1')", "status": "BACKUP_FAILED", "why": "Code: 499"}]
    found = await _look()
    assert found["pooled-1"] == ShardBackups("pooled-1", complete=True, newest=SECOND)
    assert found["pooled-2"].failed == ("S3('b1') BACKUP_FAILED: Code: 499",)
    assert not found["pooled-2"].complete


async def test_a_backup_that_never_completes_is_missing(monkeypatch: pytest.MonkeyPatch) -> None:
    world = _Store(monkeypatch)
    world.complete_after[2] = 10**9
    monkeypatch.setattr(shard_backups, "READ_S", 0.05)
    assert (await _look())["pooled-2"] == ShardBackups("pooled-2")


async def test_a_store_the_servers_keys_do_not_open_is_not_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The worker's look logs that error and goes on, so the gate must read it itself."""
    world = _Store(monkeypatch)
    world.error = PermissionError("403")
    found = await _look()
    assert found["pooled-1"].complete
    assert found["pooled-2"].unread == "PermissionError: 403"


async def test_a_backup_an_earlier_look_found_does_not_count_again(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the second oracle passes on the first one's backup, or waits for one that
    `content_backup_hours` does not make due."""
    world = _Store(monkeypatch)
    world.first = True
    world.complete_after[1] = 10**9
    monkeypatch.setattr(shard_backups, "READ_S", 0.05)
    first = await _look()
    assert (first["pooled-1"].complete, first["pooled-1"].newest) == (True, FIRST)
    found = await _look({"pooled-1": FIRST, "pooled-2": FIRST})
    assert found["pooled-1"] == ShardBackups("pooled-1", newest=FIRST)
    assert found["pooled-2"] == ShardBackups("pooled-2", complete=True, newest=SECOND)
    assert world.every == [24, 0]


def test_no_interval_makes_a_shard_with_a_fresh_backup_due() -> None:
    """The schedule the second look relies on (`content_backups.plan`)."""
    now = datetime(2030, 1, 1, 1, 1, tzinfo=UTC)
    fresh = [cast(backups.Backup, backups.parse(FIRST, complete=True))]
    window = timedelta(days=7)
    assert backups.plan(fresh, (), now, every=timedelta(hours=24), window=window).take is None
    assert backups.plan(fresh, (), now, every=timedelta(0), window=window).take


async def test_a_look_turned_away_from_a_shard_is_taken_again(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a shard whose backup the look did not start is read as missing one."""
    world = _Store(monkeypatch)
    world.turned_away = [content_backups.Result(busy=1)]
    assert (await _look())["pooled-2"].complete
    assert world.looks == 2


@pytest.mark.parametrize("newer", [False, True])
async def test_a_look_that_raised_is_named_unless_a_newer_backup_is_there(
    monkeypatch: pytest.MonkeyPatch, newer: bool
) -> None:
    """Fails when a shard whose look raised is waited for while it takes no backup: the wait
    ends at `READ_S` and the violation names no cause. What the look reports of the other
    shard's schedule is no error of it, so that shard is waited for."""
    world = _Store(monkeypatch)
    world.first = True
    world.complete_after = {1: 1, 2: 0 if newer else 10**9}
    world.noted = [
        (content_backups.BackupOverdue("late"), "content shard 1"),
        (ConnectionError("reset"), "content shard 2"),
    ]
    found = await _look({"pooled-1": FIRST, "pooled-2": FIRST})
    assert found["pooled-1"] == ShardBackups("pooled-1", complete=True, newest=SECOND)
    assert found["pooled-2"].complete is newer
    assert found["pooled-2"].look_error == ("" if newer else "ConnectionError: reset")
    assert world.reads[2] == 1


@pytest.mark.parametrize("ends", ["complete", "gone", "never"])
async def test_a_backup_running_after_its_look_raised_is_waited_for(
    monkeypatch: pytest.MonkeyPatch, ends: str
) -> None:
    """A look can raise once it sent its `BACKUP` (a delete of an old one that failed), or
    after an earlier look sent it. Fails when the shard is read once, or without a bound."""
    world = _Store(monkeypatch)
    world.noted = [(ConnectionError("reset"), "content shard 2")]
    world.running_for[2] = 10**9 if ends == "never" else 3
    world.complete_after[2] = 3 if ends == "complete" else 10**9
    if ends == "never":
        monkeypatch.setattr(shard_backups, "READ_S", 0.05)
    found = (await _look())["pooled-2"]
    if ends == "complete":
        assert found == ShardBackups("pooled-2", complete=True, newest=SECOND)
    else:
        assert found == ShardBackups("pooled-2", look_error="ConnectionError: reset")
    assert world.reads[2] == 4 if ends != "never" else world.reads[2] > 1


@pytest.mark.parametrize("started", [True, False])
async def test_a_look_that_does_not_end_is_cut_and_the_shards_are_read(
    monkeypatch: pytest.MonkeyPatch, started: bool
) -> None:
    """A look that hangs, or that another process keeps turning away. Fails when the bound is
    checked between calls alone, or when the cut leaves the reads no time."""
    world = _Store(monkeypatch)
    monkeypatch.setattr(shard_backups, "LOOK_S", 0.05)
    world.hangs = True
    world.running_for = dict.fromkeys((1, 2), 3 if started else 0)
    world.complete_after = dict.fromkeys((1, 2), 3 if started else 10**9)
    for f in (await _look()).values():
        assert (f.complete, f.look_error) == (started, "" if started else "not done after 0.05 s")


async def test_a_read_that_does_not_end_names_its_shard_alone(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a store that does not answer holds the gate past the bound."""
    world = _Store(monkeypatch)
    monkeypatch.setattr(shard_backups, "CALL_S", 0.05)
    world.stuck = 2
    found = await _look()
    assert found["pooled-1"].complete
    assert found["pooled-2"] == ShardBackups("pooled-2", unread="TimeoutError: no answer")


async def test_a_look_that_raises_as_a_whole_is_no_answer(monkeypatch: pytest.MonkeyPatch) -> None:
    """The child then fails, which ends the run as a harness error: no shard was looked at,
    so no violation names one."""
    world = _Store(monkeypatch)
    world.raises = RuntimeError("no destination")
    with pytest.raises(RuntimeError, match="no destination"):
        await _look()
    assert world.reads == {1: 0, 2: 0}


def _runner(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, backups_child: Callable[[Any], Any]
) -> Runner:
    """A runner over an empty deployment whose `backups` child is `backups_child`, given the
    payload's `over`."""
    empty = {
        **dict.fromkeys(("pg_heads", "pg_shown", "key_heads", "extracted", "pg_docs"), {}),
        **dict.fromkeys(("residue", "census"), {}),
        **dict.fromkeys(("ch_heads", "ch_embeddings", "ch_docs"), [{}]),
        **dict.fromkeys(("mirror_mismatches", "present", "finds", "vectors", "unreadable"), []),
        "markers": 0,
    }

    def child(command: str, payload: dict[str, Any]) -> Any:
        if command == "snapshot":
            return empty
        assert command == "backups"
        return backups_child(json.loads(json.dumps(payload))["over"])

    d = ContentDeployment("unit", tmp_path)
    d.shard_ports = {s: 9000 + n for n, s in enumerate(SHARDS)}
    monkeypatch.setattr(d, "child", child)
    monkeypatch.setattr(d, "search_reads", lambda: ([], []))
    load = Workload(7, {"A": "http://a"}, tmp_path)

    async def readback(_deleted: set[str]) -> tuple[dict[Any, Any], dict[Any, Any]]:
        return {}, {}

    monkeypatch.setattr(load, "readback", readback)
    return Runner(d, load, 7)


@pytest.mark.parametrize("healthy", [True, False])
async def test_the_gates_oracle_fails_on_a_failed_backup(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, healthy: bool
) -> None:
    """The gate's own exit code, from the answer of the `backups` child: fails when the
    oracle leaves the shards' backups unread."""
    failed = [] if healthy else ["b1 BACKUP_FAILED: Code: 499"]
    answer = [
        {
            "shard": s,
            "complete": True,
            "failed": [],
            "unread": "",
            "look_error": "",
            "newest": FIRST,
        }
        for s in SHARDS
    ]
    answer[1]["failed"] = failed
    over: list[Any] = []

    def child(newest: Any) -> Any:
        over.append(newest)
        return answer

    runner = _runner(monkeypatch, tmp_path, child)
    await runner.oracle()
    await runner.oracle()
    await runner.wl.client.close()
    # The second oracle names the backups the first one found.
    assert over == [{}, dict.fromkeys(SHARDS, FIRST)]
    violations = runner.report["oracles"][0]["violations"]
    if healthy:
        assert violations == [] and runner.exit_code() == 0
    else:
        assert violations == ["I5 backups of pooled-2: failed: b1 BACKUP_FAILED: Code: 499"]
        assert runner.exit_code() == 1


async def test_a_backups_child_that_fails_leaves_the_violations_found_in_the_report(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Fails when the oracle's entry is written only once every check answered."""

    def child(_newest: Any) -> Any:
        raise GateError("child backups failed")

    runner = _runner(monkeypatch, tmp_path, child)
    runner.violations = [Violation("I2", "org D deletion", "ended stuck")]
    monkeypatch.setattr(
        cold_reads, "judge", lambda _s, _r, _w, report: report.add("R", "search", "a cold read")
    )
    with pytest.raises(GateError, match="child backups failed"):
        await runner.oracle()
    await runner.wl.client.close()
    (entry,) = runner.report["oracles"]
    assert entry["violations"] == ["I2 org D deletion: ended stuck", "R search: a cold read"]


@pytest.mark.parametrize("step", ["readback", "snapshot", "judge"])
async def test_an_oracle_that_fails_before_it_judged_reports_the_violations_found(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, step: str
) -> None:
    """Fails when what the phases before the oracle found is lost with its first reads."""

    def down(*_: Any, **__: Any) -> Any:
        raise GateError(f"{step} failed")

    runner = _runner(monkeypatch, tmp_path, down)
    target, name = {
        "readback": (runner.wl, "readback"),
        "snapshot": (runner.d, "child"),
        "judge": (oracle, "judge"),
    }[step]
    monkeypatch.setattr(target, name, down)
    runner.violations = [Violation("I2", "org D deletion", "ended stuck")]
    with pytest.raises(GateError, match=f"{step} failed"):
        await runner.oracle()
    await runner.wl.client.close()
    (entry,) = runner.report["oracles"]
    assert entry["violations"] == ["I2 org D deletion: ended stuck"]


def test_a_deployment_without_shards_judges_no_backup(tmp_path: Path) -> None:
    report = Report()
    Deployment.judge_backups(cast(Any, SimpleNamespace()), report)
    assert report.violations == []

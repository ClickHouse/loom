"""I5 on content shards (scripts/gates/testsupport/fault_gate/shard_backups.py): a failed
backup, none complete within the wait, and a shard or a store that cannot be read each fail
the gate; a shard with a complete backup and no failed one passes."""

from __future__ import annotations

import json
from collections.abc import Mapping
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest

from scripts.gates.testsupport.fault_gate import shard_backups
from scripts.gates.testsupport.fault_gate.deployment import SHARDS, ContentDeployment, Deployment
from scripts.gates.testsupport.fault_gate.faults import Runner
from scripts.gates.testsupport.fault_gate.oracle import Report
from scripts.gates.testsupport.fault_gate.shard_backups import ShardBackups, judge
from scripts.gates.testsupport.fault_gate.workload import Workload
from server.core import content_directory
from server.knowledge.app import content_backups
from server.knowledge.store import content_backups as store
from server.settings import settings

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
        (None, "none is complete"),
    ],
    ids=["failed", "failed, then complete", "not read", "missing", "left out"],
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
        self.error: Exception | None = None
        self.reads = {1: 0, 2: 0}
        self.looks = 0
        monkeypatch.setattr(settings, "content_backup_destination", "http://s3:5000/bucket")
        monkeypatch.setattr(settings, "cell_number", 1)
        monkeypatch.setattr(shard_backups, "_POLL_S", 0.0)
        monkeypatch.setattr(content_backups, "run", self.run)
        monkeypatch.setattr(store, "listed", self.listed)
        monkeypatch.setattr(content_directory, "writer_client", self.client)

    async def run(self) -> None:
        self.looks += 1

    async def listed(self, _dest: Any, path: str) -> list[Any]:
        assert self.looks == 1, "a shard is read once the look that starts its backup is done"
        shard = int(path.rsplit("/", 1)[1])
        if self.error is not None and shard == 2:
            raise self.error
        self.reads[shard] += 1
        return [SimpleNamespace(complete=self.reads[shard] > self.complete_after[shard])]

    async def client(self, shard: int) -> Any:
        async def query_all(_sql: str, params: Mapping[str, str]) -> list[dict[str, str]]:
            assert params == {"under": "http://s3:5000/bucket/"}
            return self.failed[shard]

        return SimpleNamespace(query_all=query_all)


async def _look() -> dict[str, ShardBackups]:
    found = await shard_backups.look({"pooled-1": 1, "pooled-2": 2})
    return {f.shard: f for f in shard_backups.loaded(json.loads(json.dumps(found)))}


async def test_a_running_backup_is_waited_for(monkeypatch: pytest.MonkeyPatch) -> None:
    world = _Store(monkeypatch)
    world.complete_after[2] = 3
    found = await _look()
    assert found["pooled-2"] == ShardBackups("pooled-2", complete=True)
    assert world.reads == {1: 1, 2: 4}


async def test_a_failed_backup_ends_the_wait(monkeypatch: pytest.MonkeyPatch) -> None:
    world = _Store(monkeypatch)
    world.complete_after[2] = 10**9
    world.failed[2] = [{"name": "S3('b1')", "status": "BACKUP_FAILED", "why": "Code: 499"}]
    found = await _look()
    assert found["pooled-1"] == ShardBackups("pooled-1", complete=True)
    assert found["pooled-2"].failed == ("S3('b1') BACKUP_FAILED: Code: 499",)
    assert not found["pooled-2"].complete


async def test_a_backup_that_never_completes_is_missing(monkeypatch: pytest.MonkeyPatch) -> None:
    world = _Store(monkeypatch)
    world.complete_after[2] = 10**9
    monkeypatch.setattr(shard_backups, "WAIT_S", 0.05)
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


@pytest.mark.parametrize("healthy", [True, False])
async def test_the_gates_oracle_fails_on_a_failed_backup(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, healthy: bool
) -> None:
    """The gate's own exit code, from the answer of the `backups` child: fails when the
    oracle leaves the shards' backups unread."""
    empty = {
        **dict.fromkeys(("pg_heads", "pg_shown", "key_heads", "extracted", "pg_docs"), {}),
        **dict.fromkeys(("residue", "census"), {}),
        **dict.fromkeys(("ch_heads", "ch_embeddings", "ch_docs"), [{}]),
        **dict.fromkeys(("mirror_mismatches", "present", "finds", "vectors", "unreadable"), []),
        "markers": 0,
    }
    failed = [] if healthy else ["b1 BACKUP_FAILED: Code: 499"]
    backups = [{"shard": s, "complete": True, "failed": [], "unread": ""} for s in SHARDS]
    backups[1]["failed"] = failed
    asked: list[tuple[str, Any]] = []

    def child(command: str, payload: dict[str, Any]) -> Any:
        asked.append((command, payload.get("shards")))
        return {"snapshot": empty, "backups": backups}[command]

    d = ContentDeployment("unit", tmp_path)
    d.shard_ports = {s: 9000 + n for n, s in enumerate(SHARDS)}
    monkeypatch.setattr(d, "child", child)
    monkeypatch.setattr(d, "search_reads", lambda: ([], []))
    load = Workload(7, {"A": "http://a"}, tmp_path)

    async def readback(_deleted: set[str]) -> tuple[dict[Any, Any], dict[Any, Any]]:
        return {}, {}

    monkeypatch.setattr(load, "readback", readback)
    runner = Runner(d, load, 7)
    await runner.oracle()
    await load.client.close()
    assert ("backups", d.shard_ports) in asked
    violations = runner.report["oracles"][0]["violations"]
    if healthy:
        assert violations == [] and runner.exit_code() == 0
    else:
        assert violations == ["I5 backups of pooled-2: failed: b1 BACKUP_FAILED: Code: 499"]
        assert runner.exit_code() == 1


def test_a_deployment_without_shards_judges_no_backup(tmp_path: Path) -> None:
    report = Report()
    Deployment.judge_backups(cast(Any, SimpleNamespace()), report)
    assert report.violations == []

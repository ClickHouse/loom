"""The switch to content shards in Postgres mode: the stale-reader guard and the placement of
every new namespace wired in that mode alone, the boot's refusals without a replicated batch
log or a first pooled shard, and the cutover run at boot before the deployment serves, its
backup wait and drops while it serves (docs/architecture/content-shards.md#the-switch)."""

from __future__ import annotations

from typing import Any

import pytest

from server import boot, wiring
from server.core import ch, content_directory, content_placement, leases, namespace_creation, pg
from server.core import shard_replaced_tables as srt
from server.knowledge.app import content_cutover
from server.knowledge.store import batch_logs
from server.knowledge.store import content_cutover as cutover_store
from tests.unit.lifespan_calls import lifespan_calls


@pytest.fixture
def unwired(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(ch, "_STATEMENT_GUARDS", [])
    monkeypatch.setattr(namespace_creation, "_hooks", [])


# -- the wiring ------------------------------------------------------------------------------


async def test_postgres_mode_wires_the_guard_and_placement_once(
    unwired: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(pg, "enabled", lambda: True)
    wiring.wire()
    wiring.wire()
    assert ch._STATEMENT_GUARDS.count(srt.guard) == 1
    assert namespace_creation._hooks == [content_placement.place_on_creation]
    assert srt.guarded() == srt.GUARDED
    with pytest.raises(srt.ContentTableInPostgresMode):
        await ch._guard_statement("SELECT count() FROM loom.chunks", None, None)
    with pytest.raises(srt.ContentTableInPostgresMode):
        await ch._guard_statement("", "loom.document_parses", None)
    with srt.migrating():
        assert await ch._guard_statement("TRUNCATE TABLE loom.chunks", None, {}) == {}


async def test_clickhouse_only_wires_neither_and_creates_no_directory_row(
    unwired: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def placed(*_: Any) -> None:
        raise AssertionError("ClickHouse-only places no namespace")

    monkeypatch.setattr(pg, "enabled", lambda: False)
    monkeypatch.setattr(content_placement, "place_on_creation", placed)
    wiring.wire()
    assert srt.guard not in ch._STATEMENT_GUARDS and srt.guarded() == frozenset()
    assert await ch._guard_statement("SELECT 1 FROM loom.chunks", None, {"a": 1}) == {"a": 1}
    assert await namespace_creation.created(object(), "acme", ["docs"]) == []


# -- the boot's refusals ----------------------------------------------------------------------


class _Cell:
    def __init__(self, engine: str, replicas: int) -> None:
        self.row = {"engine": engine, "replicas": replicas}

    async def query_all(self, sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        return [self.row]


@pytest.mark.parametrize("engine, replicas", [("MergeTree", 0), ("ReplicatedMergeTree", 1)])
async def test_the_boot_refuses_a_batch_log_that_could_lose_a_row(
    monkeypatch: pytest.MonkeyPatch, engine: str, replicas: int
) -> None:
    async def pooled() -> bool:
        raise AssertionError("refused before the shards are read")

    monkeypatch.setattr("server.core.ch.get_client", lambda: _Cell(engine, replicas))
    monkeypatch.setattr(content_directory, "has_pooled_shard", pooled)
    with pytest.raises(batch_logs.LogNotReplicated, match="two or more ClickHouse replicas"):
        await boot.require_content_tier()


async def test_the_boot_refuses_without_a_pooled_shard_and_names_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pooled = False

    async def has_pooled() -> bool:
        return pooled

    monkeypatch.setattr("server.core.ch.get_client", lambda: _Cell("SharedMergeTree", 0))
    monkeypatch.setattr(content_directory, "has_pooled_shard", has_pooled)
    with pytest.raises(RuntimeError, match="no active pooled content shard.*loom content shard"):
        await boot.require_content_tier()
    pooled = True
    await boot.require_content_tier()


async def test_the_pooled_shard_check_reads_active_pooled_rows(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sent: list[str] = []

    async def fetchval(sql: str) -> Any:
        sent.append(sql)
        return None

    monkeypatch.setattr(pg, "fetchval", fetchval)
    assert not await content_directory.has_pooled_shard()
    assert "kind = 'pooled'" in sent[0] and "state = 'active'" in sent[0]


# -- the cutover at boot ----------------------------------------------------------------------


class _Records:
    """The cutover's progress records, and the lease held by another process `busy` times."""

    def __init__(self, busy: int = 0) -> None:
        self.records: dict[str, str] = {}
        self.busy = busy
        self.copied = 0

    async def record(self, name: str, key: str = "") -> str:
        return self.records.get(name, "")

    def lease(self, name: str, *, ttl_s: float) -> Any:
        records = self

        class _Held:
            async def __aenter__(self) -> None:
                if records.busy:
                    records.busy -= 1
                    raise leases.LeaseBusy(name)

            async def __aexit__(self, *_: Any) -> None:
                return None

        return _Held()


@pytest.fixture
def records(monkeypatch: pytest.MonkeyPatch) -> _Records:
    found = _Records(busy=2)

    async def copied(report: content_cutover.Report) -> None:
        assert srt._migrating.get()
        found.copied += 1
        found.records[cutover_store.COPIED] = "2027-01-01T00:00:00+00:00"

    async def no_sleep(_: float) -> None:
        return None

    monkeypatch.setattr(cutover_store, "record", found.record)
    monkeypatch.setattr(leases, "cluster_lease", found.lease)
    monkeypatch.setattr(content_cutover, "_copied_at", copied)
    monkeypatch.setattr(content_cutover.asyncio, "sleep", no_sleep)
    return found


async def test_the_boot_waits_while_another_process_copies_then_copies_once(
    records: _Records, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(pg, "enabled", lambda: True)
    await content_cutover.copy_all()
    assert records.copied == 1 and records.busy == 0
    # Recorded: a later boot copies nothing and takes no lease.
    records.busy = 1
    await content_cutover.copy_all()
    assert records.copied == 1 and records.busy == 1


async def test_a_namespace_that_does_not_verify_stops_the_boot(
    records: _Records, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def refused(report: content_cutover.Report) -> None:
        raise content_cutover.CutoverMismatch("1 orgs did not verify, each refusal logged")

    records.busy = 0
    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(content_cutover, "_copied_at", refused)
    with pytest.raises(content_cutover.CutoverMismatch):
        await content_cutover.copy_all()


async def test_clickhouse_only_runs_no_cutover(monkeypatch: pytest.MonkeyPatch) -> None:
    async def never(*_: Any, **__: Any) -> Any:
        raise AssertionError("ClickHouse-only reads no cutover state")

    monkeypatch.setattr(pg, "enabled", lambda: False)
    monkeypatch.setattr(cutover_store, "record", never)
    monkeypatch.setattr(content_cutover, "run", never)
    await content_cutover.copy_all()
    await content_cutover.finish_while_serving()
    await boot.start_content_cutover_finish()


async def test_steps_8_and_9_are_tried_again_until_a_run_finishes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    answers: list[Any] = [
        leases.LeaseBusy("content-cutover"),
        content_cutover.CutoverRefused("content shard 3: no backup yet"),
        content_cutover.Report(finished=True),
    ]
    slept: list[float] = []

    async def run() -> content_cutover.Report:
        answer = answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer

    async def sleep(s: float) -> None:
        slept.append(s)

    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(content_cutover, "run", run)
    monkeypatch.setattr(content_cutover.asyncio, "sleep", sleep)
    await content_cutover.finish_while_serving()
    assert answers == [] and slept == [content_cutover.RETRY_S] * 2


def test_the_lifespan_copies_before_it_enrolls_and_finishes_while_serving() -> None:
    calls = lifespan_calls()
    wanted = ["boot.start_postgres", "boot.start_content_plane", "register_process"]
    assert [c for c in calls if c in wanted] == wanted
    assert calls.index("boot.start_content_cutover_finish") > calls.index("register_process")

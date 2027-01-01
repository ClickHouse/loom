"""An org deletion's steps on content shards (`server/erasure/app/org_delete_content.py`,
docs/architecture/content-shards.md#deleting-an-org), on fakes: the content key step, the
content shard step and `loom doctor`'s dropped warehouses. The real statements are in
tests/integration/test_org_delete_content_pg.py."""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses
from collections.abc import AsyncIterator, Callable
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest
from botocore.exceptions import (
    ClientError,
    ConnectionClosedError,
    EndpointConnectionError,
    ProxyConnectionError,
    ReadTimeoutError,
    SSLError,
)
from clickhouse_connect.driver.exceptions import OperationalError

from server.cli import doctor
from server.clients import clickhouse_cloud
from server.core import ch, content_directory, content_placement, election_fence, leases, pg
from server.core.ch_errors import error_code
from server.core.content_directory import Entry, Shard, ShardRange, ShardRefused, Warehouse
from server.core.content_placement import Placed
from server.core.errors import BackendTimeoutError, BackendUnavailableError
from server.core.schema.preflight import CLUSTER_DOESNT_EXIST
from server.erasure.app import org_delete
from server.erasure.app import org_delete_content as odc
from server.erasure.store import org_content, org_deletions, org_scope
from server.erasure.store.org_deletions import Deletion
from server.knowledge.app import (
    content_backups,
    content_erasure,
    content_move_abort,
    content_writer,
)
from server.settings import settings
from tests.unit.ch_fake import server_error

NOW = datetime(2026, 6, 1, 12, tzinfo=UTC)
TEAM = Entry(
    org="acme",
    namespace="team",
    org_id=7,
    ns_id=11,
    shards=(ShardRange(0, 3, 1),),
    state="active",
    generation=1,
    writer_buckets=4,
)
# The org's second namespace, on its dedicated shard 9, mid-move to pooled shard 2.
OPS = Entry(
    org="acme",
    namespace="ops",
    org_id=7,
    ns_id=12,
    shards=(ShardRange(0, 1, 9),),
    state="moving",
    generation=2,
    writer_buckets=2,
    target=(ShardRange(0, 1, 2),),
)
POOLED = Shard(1, "pooled", "", "pool", "c1", "", 0)
# A pooled shard the directory places none of the org's namespaces on.
OTHER = Shard(2, "pooled", "", "pool", "c2", "", 0)
OWN = Shard(9, "dedicated", "acme", "acme-wh", "acme_db", "", 0)
OWN_WH = Warehouse("acme-wh", "w.acme:9440", "s.acme:9440")


class _World:
    """The directory, the shards and what the steps did, in order."""

    def __init__(self) -> None:
        self.calls: list[tuple[Any, ...]] = []
        self.org_id: int | None = 7
        self.entries = [TEAM, OPS]
        self.places = {1: [11], 9: [12]}
        self.shards = {1: POOLED, 9: OWN}
        self.warehouses = {
            "pool": Warehouse("pool", "w.pool:9440", "w.pool:9440"),
            "acme-wh": OWN_WH,
        }
        # `placement` rows by shard, as each reads back.
        self.placed: dict[int, dict[int, Placed]] = {
            1: {11: Placed(7, 11, 3, "dropped", 0, "", "")},
            9: {12: Placed(7, 12, 2, "dropping", 0, "acme", "ops")},
        }
        self.keeps = True  # whether the keeper shard keeps the ids it is given
        self.cached: tuple[int, int] | Exception = (2, 0)  # replicas read, cached bytes
        self.backups_left = True
        # Each ClickHouse Cloud service's (backup period, retention) in hours.
        self.cloud: dict[str, tuple[float, float] | Exception] = {}
        self.saved: list[Deletion] = []
        # The source shards of each namespace's flipped move whose copy is not dropped yet.
        self.moved: dict[str, list[int]] = {}
        # Every shard a move of the org named, ended ones among them: OPS's, 9 to 2.
        self.move_shards = {2, 9}
        # Each namespace's directory row under its lock, where not the row the step read.
        self.locked: dict[str, Entry] = {}
        # What each namespace's stop of its move read, and the keywords it was given.
        self.read: dict[str, Entry] = {}
        self.stop_moves: list[tuple[str, dict[str, Any]]] = []
        # The namespaces whose aborted move's last write outlasts the step's time.
        self.sending: set[str] = set()
        # The namespaces whose stop of their move never ends, as a lease take's wait longer
        # than the pass.
        self.slow: set[str] = set()
        # The namespaces whose stop of their move raises a TimeoutError of its own, as a
        # client's.
        self.timing_out: set[str] = set()
        # The shards whose writer service fails, and how.
        self.down: dict[int, Exception] = {}
        # The dedicated warehouse services, by endpoint, whose connect fails, and how.
        self.unreached: dict[str, Exception] = {}
        # The longest each cache drop waits for the cluster's replicas, in order.
        self.waits: list[float] = []
        # The calls that fail, by the name `calls` records them under, and how.
        self.fails: dict[str, Exception] = {}
        # What each read of whether ClickHouse still drops a database answers, in order, an
        # error raised: False once they run out.
        self.dropping: list[bool | Exception] = []


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> _World:
    w = _World()

    async def org_places(org: str) -> tuple[int | None, dict[int, list[int]]]:
        return w.org_id, dict(w.places) if w.org_id is not None else {}

    async def org_entries(org: str, names: Any = None) -> list[Entry]:
        return list(w.entries)

    @contextlib.asynccontextmanager
    async def leases(
        org: str, ns: str, buckets: Any, *, entry: Any = None, waited: bool = False
    ) -> AsyncIterator[None]:
        # The org's stop wait has outlasted every writer: a take wait would only stall.
        assert waited
        w.calls.append(("leases", ns, list(buckets)))
        yield None

    async def mark_dropping(entry: Entry, shards: Any = None) -> None:
        w.calls.append(("mark_dropping", entry.namespace, list(shards)))

    async def moved_from(entry: Entry) -> list[int]:
        return w.moved.get(entry.namespace, [])

    async def moved_shards(org: str) -> set[int]:
        return set(w.move_shards)

    async def stop_move(entry: Entry, **kw: Any) -> Entry:
        # An unflipped move is aborted, and its target copy marked `dropping` by the abort.
        w.stop_moves.append((entry.namespace, kw))
        if entry.namespace in w.slow:
            await asyncio.Event().wait()
        if entry.namespace in w.timing_out:
            raise TimeoutError("the client's read timed out")
        if entry.state == "moving":
            w.calls.append(("abort", entry.namespace, [r.shard for r in entry.target]))
            entry = dataclasses.replace(entry, state="active", target=())
        if entry.namespace in w.sending:
            raise content_move_abort.StillSending("the aborted move's last write may land in 60s")
        w.read[entry.namespace] = entry
        return entry

    @contextlib.asynccontextmanager
    async def writing() -> AsyncIterator[SimpleNamespace]:
        yield SimpleNamespace(conn="conn")

    async def lock_entry(_conn: Any, org: str, ns: str) -> Entry:
        return w.locked.get(ns) or w.read[ns]

    async def set_state(_w: Any, org: str, ns: str, state: str) -> None:
        w.calls.append(("set_state", ns, state))

    class Conn:
        async def fetchval(self, sql: str) -> datetime:
            assert sql == "SELECT clock_timestamp()"
            return NOW

    @contextlib.asynccontextmanager
    async def transaction() -> AsyncIterator[Conn]:
        w.calls.append(("begin",))
        yield Conn()
        w.calls.append(("commit",))

    async def delete_content_keys(conn: Any, org: str) -> int:
        w.calls.append(("delete_content_keys", org))
        return 3

    async def save(record: Deletion, conn: Any = None) -> None:
        w.calls.append(("save", record.step, conn is not None))
        w.saved.append(record)

    async def clock() -> datetime:
        return NOW

    async def registry() -> Any:
        return content_directory._Registry(1, 0.0, dict(w.shards), dict(w.warehouses))

    async def writer_client(shard_id: int) -> int:
        return shard_id

    async def warehouse_client(name: str) -> str:
        return name

    async def rows(c: int, org_id: int, ns_ids: list[int]) -> dict[int, Placed]:
        if c in w.down:
            raise w.down[c]
        return {n: p for n, p in w.placed.get(c, {}).items() if n in ns_ids}

    async def org_rows(c: int, org_id: int) -> list[Placed]:
        if c in w.down:
            raise w.down[c]
        return list(w.placed.get(c, {}).values())

    def failing(call: str) -> None:
        if call in w.fails:
            raise w.fails[call]

    async def insert(c: int, placed: list[Placed]) -> None:
        failing("insert_placed")
        w.calls.append(("insert_placed", c, placed))
        if w.keeps:
            w.placed.setdefault(c, {}).update({p.ns_id: p for p in placed})

    async def drop_database(c: str, database: str) -> None:
        failing("drop_database")
        w.calls.append(("drop_database", c, database))

    async def dropping(c: str, database: str) -> bool:
        w.calls.append(("dropping", c, database))
        answer = w.dropping.pop(0) if w.dropping else False
        if isinstance(answer, Exception):
            raise answer
        return answer

    async def forget_dropped(shard: Shard, c: str) -> bool:
        failing("forget_backups")
        w.calls.append(("forget_backups", shard.shard))
        return w.backups_left

    async def content_shard_client(host: str, port: int, database: str) -> str:
        # Reached through `service_clients` alone: the step's other clients are faked above.
        endpoint = f"{host}:{port}"
        if endpoint in w.unreached:
            raise w.unreached[endpoint]
        return endpoint

    async def drop_cache(c: str, wait_s: float) -> None:
        failing("drop_cache")
        w.calls.append(("drop_cache", c))
        w.waits.append(wait_s)

    async def cached_bytes(c: str) -> tuple[int, int]:
        if isinstance(w.cached, Exception):
            raise w.cached
        return w.cached

    async def backup_configuration(service: str) -> clickhouse_cloud.BackupConfiguration:
        found = w.cloud[service]
        if isinstance(found, Exception):
            raise found
        return clickhouse_cloud.BackupConfiguration(*found)

    async def forget_org(org: str, org_id: int, names: Any, limit: int) -> None:
        w.calls.append(("forget_org", org, org_id, list(names)))

    monkeypatch.setattr(content_directory, "org_places", org_places)
    monkeypatch.setattr(content_directory, "org_entries", org_entries)
    monkeypatch.setattr(content_directory, "writing", writing)
    monkeypatch.setattr(content_directory, "lock_entry", lock_entry)
    monkeypatch.setattr(content_directory, "set_state", set_state)
    monkeypatch.setattr(content_directory, "registry", registry)
    monkeypatch.setattr(content_directory, "writer_client", writer_client)
    monkeypatch.setattr(content_directory, "warehouse_client", warehouse_client)
    monkeypatch.setattr(ch, "content_shard_client", content_shard_client)
    monkeypatch.setattr(content_directory, "forget_org", forget_org)
    monkeypatch.setattr(content_writer, "operation_leases", leases)
    monkeypatch.setattr(content_erasure, "mark_dropping", mark_dropping)
    monkeypatch.setattr(content_erasure, "moved_from", moved_from)
    monkeypatch.setattr(content_erasure, "moved_shards", moved_shards)
    monkeypatch.setattr(content_erasure, "stop_move", stop_move)
    monkeypatch.setattr(election_fence, "transaction", transaction)
    monkeypatch.setattr(org_scope, "delete_content_keys", delete_content_keys)
    monkeypatch.setattr(org_deletions, "save", save)
    monkeypatch.setattr(org_deletions, "clock", clock)
    monkeypatch.setattr(content_placement, "rows", rows)
    monkeypatch.setattr(content_placement, "org_rows", org_rows)
    monkeypatch.setattr(content_placement, "insert", insert)
    monkeypatch.setattr(org_content, "drop_database", drop_database)
    monkeypatch.setattr(org_content, "dropping", dropping)
    monkeypatch.setattr(org_content, "drop_cache", drop_cache)
    monkeypatch.setattr(org_content, "cached_bytes", cached_bytes)
    monkeypatch.setattr(content_backups, "forget_dropped", forget_dropped)
    monkeypatch.setattr(clickhouse_cloud, "backup_configuration", backup_configuration)
    monkeypatch.setattr(settings, "cell_number", 3)
    monkeypatch.setattr(settings, "ch_cluster", "default")
    return w


def _record(step: str = "content_keys", **kw: Any) -> Deletion:
    return Deletion(org="acme", stop_from=NOW, d_s=0.0, step=step, **kw)


def _ample() -> float:
    """The time left in a pass that never runs out."""
    return 600.0


def _follows() -> bool:
    """A pass's lead that another namespace took: each abort and drop is refused for a wait
    longer than its bound."""
    return False


def _lead() -> Callable[[], bool]:
    """A new pass's lead, which the first namespace that asks for it takes."""
    return org_delete._Pass([], 600, NOW).lead


async def test_the_key_step_stops_every_namespace_then_deletes_the_keys_in_one_commit(
    world: _World,
) -> None:
    """Fails when a namespace can still write or be read when its keys go, when the keys,
    the content id and the step land in different transactions, or when a run again moves
    `unreadable_at`."""
    record = _record()
    assert await odc.key_step(record, _ample, abort_left_s=_ample, leads=_follows)
    assert world.calls == [
        # In name order. An unflipped move is aborted first, then its dedicated shard turns.
        ("abort", "ops", [2]),
        ("leases", "ops", [0, 1]),
        ("mark_dropping", "ops", [9]),
        ("set_state", "ops", "dropping"),
        ("leases", "team", [0, 1, 2, 3]),
        ("mark_dropping", "team", [1]),
        ("set_state", "team", "dropping"),
        ("begin",),
        ("delete_content_keys", "acme"),
        ("save", "pg", True),
        ("commit",),
    ]
    assert record.content == {"org_id": 7} and record.unreadable_at == NOW
    assert record.step == "pg" and record.cursor is None
    # A run again (a count that found rows sends the org back) keeps the first time.
    record.step, record.unreadable_at = "content_keys", NOW - timedelta(days=1)
    await odc.key_step(record, _ample, abort_left_s=_ample, leads=_follows)
    assert record.unreadable_at == NOW - timedelta(days=1)


async def test_a_key_step_run_again_leaves_out_the_dedicated_shards_the_shard_step_dropped(
    world: _World,
) -> None:
    """`loom org erase` on an org stuck in its shard step after a dedicated database was
    dropped starts at the key step again. Fails when that run writes to the dropped
    database (UNKNOWN_DATABASE on every run, so the org stays stuck for good), or when a
    pooled shard of a namespace already `dropping` is not marked again: a held erasure that
    stopped leaves the directory row `dropping` with its `placement` rows `active`."""
    world.entries = [
        dataclasses.replace(TEAM, state="dropping"),
        dataclasses.replace(OPS, target=(), state="dropping"),
        dataclasses.replace(OPS, namespace="docs", ns_id=13, target=(), state="dropping"),
    ]
    # ops moved from pooled shard 2, whose source copy its move has not dropped yet.
    world.moved = {"ops": [2]}
    await odc.key_step(_record(), _ample, abort_left_s=_ample, leads=_follows)
    assert world.calls == [
        # docs, on its dedicated shard alone: no lease taken, no shard written.
        # ops: its dedicated shard is left out; the move's source copy is marked again.
        ("leases", "ops", [0, 1]),
        ("mark_dropping", "ops", [2]),
        ("leases", "team", [0, 1, 2, 3]),
        ("mark_dropping", "team", [1]),
        ("begin",),
        ("delete_content_keys", "acme"),
        ("save", "pg", True),
        ("commit",),
    ]


async def test_a_key_step_out_of_time_saves_the_last_namespace_it_stopped_and_goes_on_after_it(
    world: _World,
) -> None:
    """Fails when the key step stops every namespace however long its share of the pass, so
    an org of many namespaces holds the pass past its deadline; when a step cut short
    deletes the keys or moves the record; or when the next pass stops the first namespaces
    again, so an org whose namespaces take longer than a pass never reaches its commit."""
    left = iter([1.0, 0.0])
    record = _record()
    assert not await odc.key_step(record, lambda: next(left), abort_left_s=_ample, leads=_follows)
    assert world.calls == [
        ("abort", "ops", [2]),
        ("leases", "ops", [0, 1]),
        ("mark_dropping", "ops", [9]),
        ("set_state", "ops", "dropping"),
        ("save", "content_keys", False),
    ]
    assert record.cursor == {"stopped": "ops"}
    assert (record.step, record.content, record.unreadable_at) == ("content_keys", None, None)
    world.calls.clear()
    assert await odc.key_step(record, _ample, abort_left_s=_ample, leads=_follows)
    assert [c[:2] for c in world.calls if c[0] == "leases"] == [("leases", "team")]
    assert world.calls[-1] == ("commit",) and (record.step, record.cursor) == ("pg", None)


async def test_a_key_step_that_fails_on_a_namespace_goes_on_from_that_one(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the cursor moves past a namespace before its stop returned, so a run after
    the failure leaves it writable and readable when the keys go."""
    marked = content_erasure.mark_dropping

    async def mark_dropping(entry: Entry, shards: Any = None) -> None:
        if entry.namespace == "team":
            raise ConnectionError("the shard did not answer")
        await marked(entry, shards)

    monkeypatch.setattr(content_erasure, "mark_dropping", mark_dropping)
    record = _record()
    with pytest.raises(ConnectionError):
        await odc.key_step(record, _ample, abort_left_s=_ample, leads=_follows)
    assert record.cursor == {"stopped": "ops"}
    monkeypatch.setattr(content_erasure, "mark_dropping", marked)
    world.calls.clear()
    assert await odc.key_step(record, _ample, abort_left_s=_ample, leads=_follows)
    assert world.calls[:3] == [
        ("leases", "team", [0, 1, 2, 3]),
        ("mark_dropping", "team", [1]),
        ("set_state", "team", "dropping"),
    ]


async def test_a_key_step_whose_transaction_fails_leaves_the_record_as_it_was(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a rolled-back transaction leaves the record at the batches with an
    `unreadable_at`, which the job's failure handler would then save: the keys would still
    exist, and the first-time rule would keep that false time for good. Its cursor keeps the
    namespaces stopped, so the run after goes straight to the transaction."""

    class Conn:
        async def fetchval(self, sql: str) -> datetime:
            return NOW

    @contextlib.asynccontextmanager
    async def transaction() -> AsyncIterator[Conn]:
        yield Conn()
        raise ConnectionError("the connection dropped at the commit")

    monkeypatch.setattr(election_fence, "transaction", transaction)
    record = _record()
    with pytest.raises(ConnectionError):
        await odc.key_step(record, _ample, abort_left_s=_ample, leads=_follows)
    assert (record.step, record.content, record.unreadable_at) == ("content_keys", None, None)
    assert record.cursor == {"stopped": "team"}


async def test_an_org_with_no_content_namespace_deletes_its_keys_and_keeps_no_id(
    world: _World,
) -> None:
    world.org_id, world.entries = None, []
    record = _record()
    assert await odc.key_step(record, _ample, abort_left_s=_ample, leads=_follows)
    assert world.calls == [
        ("begin",),
        ("delete_content_keys", "acme"),
        ("save", "pg", True),
        ("commit",),
    ]
    assert record.content is None and record.unreadable_at is None
    # Its shard step has nothing to do.
    assert await odc.shard_step(record, _ample) is True and world.calls[-1] == ("commit",)


async def test_the_shard_step_waits_for_the_masking_pass_on_a_pooled_shard(world: _World) -> None:
    """Fails when a dedicated database is dropped, or a directory row deleted, while a
    pooled shard still holds a namespace of the org."""
    world.placed[1][11] = Placed(7, 11, 2, "dropping", 0, "acme", "team")
    record = _record("content_shards", content={"org_id": 7})
    assert await odc.shard_step(record, _ample) is False
    assert world.calls == []


async def test_a_flipped_moves_source_copy_is_dropped_and_waited_for_too(
    world: _World,
) -> None:
    """Fails when the key step leaves the source copy a flipped move keeps until its drop
    `draining`, which the masking pass then masks for good and never drops, or when the
    shard step goes on before the masking pass dropped that copy on its pooled shard."""
    world.moved = {"team": [4]}
    world.move_shards.add(4)
    world.shards[4] = dataclasses.replace(POOLED, shard=4, database="c4")
    await odc.key_step(_record(), _ample, abort_left_s=_ample, leads=_follows)
    assert ("mark_dropping", "team", [1, 4]) in world.calls
    world.calls.clear()
    world.placed[4] = {11: Placed(7, 11, 2, "dropping", 0, "acme", "team")}
    record = _record("content_shards", content={"org_id": 7})
    assert await odc.shard_step(record, _ample) is False
    assert world.calls == []
    # Once the pass dropped it, the step goes on as for the org's own namespaces.
    world.placed[4][11] = Placed(7, 11, 3, "dropped", 0, "", "")
    assert await odc.shard_step(record, _ample) is True
    assert world.calls[-1] == ("forget_org", "acme", 7, ["acme-wh"])


async def test_an_unflipped_moves_target_copy_is_aborted_and_waited_for(world: _World) -> None:
    """Fails when the key step stops a namespace mid-move without aborting its move, so a
    run of the move flips it onto a full copy after the deletion, or when the shard step
    goes on before the masking pass dropped what the move copied to a pooled shard that the
    directory no longer names, or another copy of the org's left there."""
    await odc.key_step(_record(), _ample, abort_left_s=_ample, leads=_follows)
    assert world.calls.index(("abort", "ops", [2])) < world.calls.index(("leases", "ops", [0, 1]))
    world.calls.clear()
    world.shards[2] = OTHER
    # The abort's `dropping` row on the target, and an erased id's on the pooled shard.
    world.placed[2] = {12: Placed(7, 12, 3, "dropping", 0, "acme", "ops")}
    world.placed[1][10] = Placed(7, 10, 2, "dropping", 0, "acme", "team")
    record = _record("content_shards", content={"org_id": 7})
    assert await odc.shard_step(record, _ample) is False
    world.placed[1][10] = Placed(7, 10, 3, "dropped", 0, "", "")
    assert await odc.shard_step(record, _ample) is False
    assert world.calls == []
    world.placed[2][12] = Placed(7, 12, 4, "dropped", 0, "", "")
    assert await odc.shard_step(record, _ample) is True
    assert world.calls[-1] == ("forget_org", "acme", 7, ["acme-wh"])


async def test_the_shard_step_reads_no_pooled_shard_the_org_never_held_a_row_on(
    world: _World,
) -> None:
    """Fails when the step reads every pooled shard of the cell: one that does not answer, a
    lost shard or one a whole restore is restoring into, then holds every org's deletion
    there. A shard one of the org's moves named, ended or not, is still read."""
    world.shards[8] = dataclasses.replace(POOLED, shard=8, database="c8")
    world.down = {8: ConnectionError("shard 8 does not answer")}
    record = _record("content_shards", content={"org_id": 7})
    assert await odc.shard_step(record, _ample) is True
    assert world.calls[-1] == ("forget_org", "acme", 7, ["acme-wh"])
    world.calls.clear()
    world.move_shards.add(8)
    assert await odc.shard_step(record, _ample) is False
    assert world.calls == []


def _failed_connect(cause: Exception) -> BackendUnavailableError:
    """A connect that failed with `cause`, wrapped as `connect_once` wraps it."""
    e = BackendUnavailableError("a content shard's ClickHouse service did not answer")
    e.__cause__ = cause
    return e


def _lost_statement(cause: Exception) -> BackendUnavailableError:
    """A statement on a connected client whose connection dropped with `cause`, and whose
    resend failed too, wrapped as `CHClient._attempts` wraps it."""
    e = BackendUnavailableError("ClickHouse is unavailable")
    e.__cause__ = cause
    return e


def _lease_store_down(cause: Exception) -> leases.LeaseUnavailable:
    """A lease take the lease store did not answer, raised from `cause` as
    `leases._store_call` raises Postgres's outage."""
    e = leases.PostgresLeaseUnavailable("the lease store did not answer", operation="take")
    e.__cause__ = cause
    return e


@pytest.mark.parametrize(
    "failure",
    [
        ConnectionError("connection refused"),
        OperationalError("Network Error"),
        BackendUnavailableError("a content shard's ClickHouse service did not answer"),
        server_error("Timeout exceeded while reading from socket", code=210),
    ],
)
async def test_a_pooled_shard_that_does_not_answer_holds_the_shard_step_without_a_round(
    world: _World, failure: Exception, caplog: pytest.LogCaptureFixture
) -> None:
    """Fails when a pooled shard one of the org's moves named, and that is down, fails the
    step, which counts a round: three passes of it leave the deletion stuck, though the step
    waits for a replica that does not answer, and the next pass reads the shard again."""
    world.shards[8] = dataclasses.replace(POOLED, shard=8, database="c8")
    world.move_shards.add(8)
    world.down = {8: failure}
    record = _record("content_shards", content={"org_id": 7})
    with caplog.at_level("WARNING", logger=odc.log.name):
        assert await odc.shard_step(record, _ample) is False
    assert "waits for pooled shard 8, which cannot answer now" in caplog.text
    assert world.calls == []


async def test_a_pooled_shard_wait_logs_what_failed_under_a_failed_connect(
    world: _World, caplog: pytest.LogCaptureFixture
) -> None:
    """Fails when the wait's log line shows a failed connect's wrapper, whose text is the
    same for every cause, in place of what failed: the line repeats at every pass while the
    shard is down and is the one place that says why."""
    world.shards[8] = dataclasses.replace(POOLED, shard=8, database="c8")
    world.move_shards.add(8)
    world.down = {8: _failed_connect(ConnectionRefusedError("connection refused by c8"))}
    with caplog.at_level("WARNING", logger=odc.log.name):
        assert (
            await odc.shard_step(_record("content_shards", content={"org_id": 7}), _ample) is False
        )
    assert "pooled shard 8, which cannot answer now: connection refused by c8" in caplog.text
    assert "did not answer" not in caplog.text


async def test_a_keeper_that_does_not_answer_holds_the_shard_step_before_any_drop(
    world: _World, caplog: pytest.LogCaptureFixture
) -> None:
    """Fails when the keeper, the pooled shard that keeps a dropped dedicated shard's ids,
    fails the step while it does not answer: an org with only dedicated shards and no moves
    reads it alone, and three passes of a round each leave the deletion stuck. No database
    drops before it answers, and a keeper that answers with an error fails the step."""
    world.places, world.move_shards = {9: [12]}, set()
    world.down = {1: ConnectionError("connection refused")}
    record = _record("content_shards", content={"org_id": 7})
    with caplog.at_level("WARNING", logger=odc.log.name):
        assert await odc.shard_step(record, _ample) is False
    assert "waits for pooled shard 1, which cannot answer now: connection refused" in caplog.text
    assert not [c for c in world.calls if c[0] in ("insert_placed", "drop_database")]
    world.down = {1: _failed_connect(server_error("Authentication failed", code=516))}
    with pytest.raises(BackendUnavailableError):
        await odc.shard_step(record, _ample)
    world.down = {}
    assert await odc.shard_step(record, _ample) is True
    assert ("drop_database", "acme-wh", "acme_db") in world.calls


@pytest.mark.parametrize(
    "failure",
    [
        server_error("Table c8.placement does not exist", code=60),
        _failed_connect(server_error("Authentication failed", code=516)),
        RuntimeError("a program error"),
    ],
)
async def test_a_pooled_shard_that_answers_with_an_error_fails_the_shard_step(
    world: _World, failure: Exception
) -> None:
    """Fails when a shard that answered, with an error a retry meets again, is taken for one
    that does not answer: the deletion would wait on it for good, with no round."""
    world.shards[8] = dataclasses.replace(POOLED, shard=8, database="c8")
    world.move_shards.add(8)
    world.down = {8: failure}
    record = _record("content_shards", content={"org_id": 7})
    with pytest.raises(type(failure)):
        await odc.shard_step(record, _ample)
    assert world.calls == []


async def test_a_pooled_shard_whose_endpoint_is_not_host_port_fails_the_shard_step_naming_it(
    world: _World, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Fails when a pooled shard whose registry row was edited by hand to a service endpoint
    that is not host:port is taken for one that does not answer, which the deletion would
    wait on for good, with no round; or when no log line names the shard and the endpoint,
    which the error's own text, the round's reason, does not."""
    world.warehouses["pool"] = Warehouse("pool", "no-port", "no-port")

    async def writer_client(shard_id: int) -> int:
        shard = world.shards[shard_id]
        content_directory.writer_route(shard, world.warehouses[shard.warehouse])
        return shard_id

    monkeypatch.setattr(content_directory, "writer_client", writer_client)
    record = _record("content_shards", content={"org_id": 7})
    with caplog.at_level("WARNING", logger=odc.log.name):
        with pytest.raises(BackendUnavailableError, match="host:port"):
            await odc.shard_step(record, _ample)
    assert "org 'acme' fails on pooled shard 1: " in caplog.text
    assert "endpoint 'no-port'" in caplog.text
    assert "waits for" not in caplog.text
    assert world.calls == []


async def test_a_namespace_that_turned_moving_since_its_read_refuses_its_stop(
    world: _World,
) -> None:
    """Fails when the directory row of a namespace whose move started after the key step
    read it turns `dropping`, which clears the move's target: the move then copies on and
    leaves its target copy, which no row names `dropping`, for good. The cursor stays, so
    the next pass aborts the move."""
    moving = dataclasses.replace(TEAM, state="moving", target=(ShardRange(0, 3, 2),))
    world.locked = {"team": moving}
    record = _record()
    with pytest.raises(ShardRefused, match="next pass aborts it"):
        await odc.key_step(record, _ample, abort_left_s=_ample, leads=_follows)
    assert ("set_state", "team", "dropping") not in world.calls
    assert record.cursor == {"stopped": "ops"} and record.step == "content_keys"


@pytest.mark.parametrize(
    "now",
    [
        # A move that started after the step's read and flipped before its leases.
        dataclasses.replace(TEAM, shards=(ShardRange(0, 3, 2),), generation=2),
        dataclasses.replace(TEAM, writer_buckets=8),
        dataclasses.replace(TEAM, ns_id=13, generation=1),
        # A restore that ended on the same shards, one generation up.
        dataclasses.replace(TEAM, generation=2),
    ],
    ids=["flipped", "rebucketed", "renumbered", "restored"],
)
async def test_a_namespace_that_moved_since_its_read_refuses_its_stop(
    world: _World, now: Entry
) -> None:
    """Fails when the directory row of a namespace that a flip, a change of writer buckets,
    a renumbering or a restore changed after the key step read it turns `dropping`: the
    marks went to the shards it left, or one generation above the one it left, under the
    `active` rows of the new one, and the leases missed the buckets it gained, so an
    `active` `placement` row stays, which the masking pass neither masks nor drops, and the
    shard step waits on it at every pass. The cursor stays, so the next pass stops the
    namespace as it is then."""
    world.locked = {"team": now}
    record = _record()
    with pytest.raises(ShardRefused, match="stops it as it is now"):
        await odc.key_step(record, _ample, abort_left_s=_ample, leads=_follows)
    assert ("set_state", "team", "dropping") not in world.calls
    assert record.cursor == {"stopped": "ops"} and record.step == "content_keys"


async def test_a_key_step_bounds_a_moves_abort_and_drop_by_the_time_given_for_them(
    world: _World,
) -> None:
    """Fails when the key step's abort of an unflipped move, or its drop of an aborted one,
    is not given the time its caller gives for them: their waits would run past the pass, or
    the org's share, which can be shorter than an abort's lease wait at every pass, would
    refuse it. Fails too when a key step given its pass's lead refuses them for their wait
    at the first namespace it stops, the one after its cursor, or leaves any after that one
    with no bound."""

    def abort_left() -> float:
        return 700.0

    assert await odc.key_step(_record(), _ample, abort_left_s=abort_left, leads=_follows)
    assert world.stop_moves == [("ops", {"left_s": abort_left}), ("team", {"left_s": abort_left})]
    world.stop_moves.clear()
    assert await odc.key_step(_record(), _ample, abort_left_s=abort_left, leads=_lead())
    assert world.stop_moves == [("ops", {"left_s": None}), ("team", {"left_s": abort_left})]
    world.stop_moves.clear()
    record = _record(cursor={"stopped": "ops"})
    assert await odc.key_step(record, _ample, abort_left_s=abort_left, leads=_lead())
    assert world.stop_moves == [("team", {"left_s": None})]


async def test_an_org_deletion_bounds_a_moves_abort_by_the_pass_and_none_where_it_leads(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the content key step bounds a move's abort by the org's share of the pass:
    at the longest lease TTL the abort's lease wait is longer than the half of the pass an
    org gets while another org is due, so the abort waits at every pass and the org's keys
    are never deleted. Fails too when the abort of the first namespace the step reaches is
    refused for its wait. With a lease wait as long as the pass's budget, an abort refused
    there waits (StillSending) at every pass, since the work before it leaves less time
    than the budget, and no later pass gives it more, so no round is ever counted."""
    monkeypatch.setattr(settings, "content_writer_lease_ttl_seconds", 300)
    wait_s = content_writer.operation_wait_bound_s()
    other = Deletion(org="beta", stop_from=NOW, d_s=0.0, step="content_keys")
    work = org_delete._Pass([_record(), other], wait_s, NOW)
    assert org_delete._share(work, 2)() < wait_s
    with pytest.raises(content_move_abort.StillSending):
        await content_move_abort.abort(OPS, left_s=work.left_s)
    assert await org_delete._content_keys(work) == 0
    assert world.stop_moves == [
        ("ops", {"left_s": None}),
        ("team", {"left_s": work.left_s}),
        ("ops", {"left_s": work.left_s}),
        ("team", {"left_s": work.left_s}),
    ]


async def test_an_org_with_nothing_left_to_stop_leaves_the_lead_to_the_next_namespace(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the lead goes to the first org due rather than to the first namespace the
    step reaches: an org due before, with only its commit left after a failed transaction or
    with no content namespace, takes it and stops nothing. The next org's abort, with a
    lease wait as long as the pass's budget, then has the pass's time left as its bound and
    waits at every pass where such an org comes first, with no round counted."""
    monkeypatch.setattr(settings, "content_writer_lease_ttl_seconds", 300)
    wait_s = content_writer.operation_wait_bound_s()
    committing = Deletion(
        org="aaa", stop_from=NOW, d_s=0.0, step="content_keys", cursor={"stopped": "team"}
    )
    moving = Deletion(org="mmm", stop_from=NOW, d_s=0.0, step="content_keys")
    work = org_delete._Pass([committing, moving], wait_s, NOW)
    with pytest.raises(content_move_abort.StillSending):
        await content_move_abort.abort(OPS, left_s=work.left_s)
    assert await org_delete._content_keys(work) == 0
    assert committing.step == moving.step == "pg"
    assert world.stop_moves == [("ops", {"left_s": None}), ("team", {"left_s": work.left_s})]


async def test_the_oldest_deletion_leads_the_key_step_whatever_its_name(world: _World) -> None:
    """Fails when the orgs at the key step go in name order: in a cell where orgs are
    deleted often, an org named late loses the lead at every pass where a newer org named
    before it has a namespace to stop, and its abort, with a lease wait as long as the pass,
    waits at each one with no round counted."""
    newer = Deletion(org="aaa", stop_from=NOW + timedelta(hours=1), d_s=0.0, step="content_keys")
    older = Deletion(org="mmm", stop_from=NOW, d_s=0.0, step="content_keys")
    work = org_delete._Pass([newer, older], 600, NOW)
    assert await org_delete._content_keys(work) == 0
    assert [c[1] for c in world.calls if c[0] == "delete_content_keys"] == ["mmm", "aaa"]
    bounds = [kw["left_s"] for _, kw in world.stop_moves]
    assert bounds == [None, work.left_s, work.left_s, work.left_s]


async def test_a_key_step_whose_aborted_move_still_sends_goes_on_at_the_next_pass(
    world: _World,
) -> None:
    """Fails when the key step waits for an aborted move's last write past the org's share
    of the pass, or counts that wait as a failure, a round towards a stuck deletion: the org
    waits, its cursor keeps the namespace before, and the next pass, which reaches that
    namespace first, finishes the drop, not refused for its wait."""
    world.sending = {"team"}
    record = _record()
    work = org_delete._Pass([record], 600, NOW)
    assert await org_delete._content_keys(work) == 1
    assert record.rounds == 0 and record.step == "content_keys"
    assert record.cursor == {"stopped": "ops"}
    assert world.saved[-1] is record and ("set_state", "team", "dropping") not in world.calls
    world.sending.clear()
    world.calls.clear()
    world.stop_moves.clear()
    assert await org_delete._content_keys(org_delete._Pass([record], 600, NOW)) == 0
    assert world.stop_moves == [("team", {"left_s": None})]
    assert world.calls[:3] == [
        ("leases", "team", [0, 1, 2, 3]),
        ("mark_dropping", "team", [1]),
        ("set_state", "team", "dropping"),
    ]


async def test_a_leading_move_end_longer_than_the_pass_fails_the_step(world: _World) -> None:
    """Fails when the move's abort or drop of the namespace that leads the pass's key step
    runs past the pass's time left: the supervisor then cancels the pass inside the step,
    which counts no round, and the orgs' later steps starve at every pass. The step fails
    before the namespace's leases or its directory row, and its cursor moves past nothing."""
    world.slow = {"ops"}
    record = _record()
    async with asyncio.timeout(5):
        with pytest.raises(odc.PassTooShort, match="namespace 'ops' did not end"):
            await odc.key_step(record, _ample, abort_left_s=lambda: 0.05, leads=_lead())
    assert [c for c in world.calls if c[0] in ("leases", "set_state")] == []
    assert record.cursor is None


async def test_a_leading_move_ends_own_timeout_is_not_taken_for_the_pass_cut(
    world: _World,
) -> None:
    """Fails when a TimeoutError the lead's stop raises itself, as a client's, before the
    pass's time runs out, comes out as PassTooShort, whose message blames the pass."""
    world.timing_out = {"ops"}
    with pytest.raises(TimeoutError):
        await odc.key_step(_record(), _ample, abort_left_s=_ample, leads=_lead())
    assert world.stop_moves == [("ops", {"left_s": None})]


async def test_a_leading_move_end_cut_at_every_pass_turns_the_deletion_stuck(
    world: _World,
) -> None:
    """Fails when the lead's cut counts no round, or the record is not saved with it: an
    abort longer than every pass, as a take's wait at the longest lease TTL with a write
    timeout of minutes, would hold the org at the key step for good. After the rounds the
    deletion is stuck with the cut as its cause."""
    world.slow = {"ops"}
    record = _record()
    for rounds in (1, 2, 3):
        async with asyncio.timeout(5):
            await org_delete._content_keys(org_delete._Pass([record], 0.1, NOW))
        assert record.rounds == rounds and world.saved[-1] is record
    assert record.step == org_delete.STUCK
    assert record.cursor == {"failed": "PassTooShort"}


async def test_a_dedicated_shard_keeps_its_ids_before_its_database_and_backups_go(
    world: _World,
) -> None:
    """Fails when a dedicated database is dropped before the warehouse's caches are read or
    a pooled shard keeps its namespaces' ids, when the caches are not read back empty after
    it, or when the directory rows go before the deletion records its warehouses and times."""
    record = _record("content_shards", content={"org_id": 7})
    assert await odc.shard_step(record, _ample) is True
    kept = Placed(7, 12, 3, "dropped", 3, "", "")
    assert world.calls == [
        ("drop_cache", "w.acme:9440"),
        ("drop_cache", "s.acme:9440"),
        ("insert_placed", 1, [kept]),
        ("dropping", "acme-wh", "acme_db"),
        ("drop_database", "acme-wh", "acme_db"),
        ("dropping", "acme-wh", "acme_db"),
        ("forget_backups", 9),
        ("drop_cache", "w.acme:9440"),
        ("drop_cache", "s.acme:9440"),
        ("save", "content_shards", False),
        ("forget_org", "acme", 7, ["acme-wh"]),
    ]
    expire = NOW + timedelta(days=2 * settings.content_backup_window_days)
    assert (record.dropped_at, record.backups_expire_at) == (NOW, expire)
    assert record.content == {
        "org_id": 7,
        "warehouses": [
            {"name": "acme-wh", "services": ["w.acme:9440", "s.acme:9440"], "cloud_service": ""}
        ],
    }
    # A run again, after the directory rows went: the recorded warehouse is forgotten again,
    # and the first drop's times stay.
    world.calls.clear()
    world.shards, world.places = {1: POOLED}, {}
    later = record.backups_expire_at
    assert await odc.shard_step(record, _ample) is True
    assert world.calls == [
        ("save", "content_shards", False),
        ("forget_org", "acme", 7, ["acme-wh"]),
    ]
    assert record.backups_expire_at == later


async def test_a_cache_drop_waits_for_the_replicas_at_most_the_org_s_time_left(
    world: _World, caplog: pytest.LogCaptureFixture
) -> None:
    """Fails when a cache drop `ON CLUSTER` is not handed the org's time left, so a replica
    that is down holds the pass for the server's whole DDL task timeout, or when a step
    with no time left drops a cache or a database."""
    record = _record("content_shards", content={"org_id": 7})
    assert await odc.shard_step(record, lambda: 42.5) is True
    assert world.waits == [42.5] * 4  # each service, before and after the database drop
    world.calls.clear()
    record = _record("content_shards", content={"org_id": 7})
    with caplog.at_level("INFO", logger=odc.log.name):
        assert await odc.shard_step(record, lambda: 0.0) is False
    assert not [c for c in world.calls if c[0] in ("drop_cache", "drop_database")]
    assert "caches wait for the next pass: the org's time in this pass ran out" in caplog.text


@pytest.mark.parametrize(
    "failure",
    [
        _failed_connect(ConnectionRefusedError("connection refused by s.acme")),
        # A connect queued behind one that just failed.
        BackendUnavailableError("a content shard's ClickHouse service did not answer"),
    ],
)
async def test_a_dedicated_service_that_does_not_answer_its_connect_holds_the_step_without_a_round(
    world: _World, failure: Exception, caplog: pytest.LogCaptureFixture
) -> None:
    """Fails when a dedicated warehouse's service that does not answer the connect fails the
    step, which counts a round: three passes of it leave the deletion stuck, though a
    process already connected to it waits at its cache drop. No database drops before it
    answers."""
    world.unreached["s.acme:9440"] = failure
    record = _record("content_shards", content={"org_id": 7})
    with caplog.at_level("WARNING", logger=odc.log.name):
        assert await odc.shard_step(record, _ample) is False
    assert "waits for a service of warehouse acme-wh, which cannot answer now: " in caplog.text
    assert not [c for c in world.calls if c[0] in ("drop_cache", "drop_database")]
    world.unreached.clear()
    assert await odc.shard_step(record, _ample) is True


@pytest.mark.parametrize(
    ("search", "failure", "named"),
    [
        (
            "s.acme:9440",
            _failed_connect(server_error("Authentication failed", code=516)),
            "Authentication failed",
        ),
        # A registry row edited by hand: no connect is tried.
        ("no-port", None, "endpoint 'no-port'"),
    ],
)
async def test_a_dedicated_service_whose_connect_fails_otherwise_fails_the_shard_step(
    world: _World,
    search: str,
    failure: Exception | None,
    named: str,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Fails when a service that refused the connect, or one whose endpoint is not
    host:port, is taken for one that does not answer: the deletion would wait on it for
    good, with no round. Or when no log line names the warehouse and what failed, which the
    error's own text, the round's reason, does not."""
    world.warehouses["acme-wh"] = Warehouse("acme-wh", OWN_WH.writer, search)
    if failure is not None:
        world.unreached[search] = failure
    with caplog.at_level("WARNING", logger=odc.log.name):
        with pytest.raises(BackendUnavailableError):
            await odc.shard_step(_record("content_shards", content={"org_id": 7}), _ample)
    assert "org 'acme' fails on a service of warehouse acme-wh: " in caplog.text
    assert named in caplog.text
    assert not [c for c in world.calls if c[0] in ("drop_cache", "drop_database")]


async def test_a_shard_whose_ids_are_kept_already_is_not_written_again(world: _World) -> None:
    world.placed[1][12] = Placed(7, 12, 3, "dropped", 3, "", "")
    assert await odc.shard_step(_record("content_shards", content={"org_id": 7}), _ample) is True
    assert not [c for c in world.calls if c[0] == "insert_placed"]


async def test_a_keeper_that_does_not_read_its_ids_back_stops_the_drop(world: _World) -> None:
    world.keeps = False
    with pytest.raises(RuntimeError, match="did not take"):
        await odc.shard_step(_record("content_shards", content={"org_id": 7}), _ample)
    assert not [c for c in world.calls if c[0] == "drop_database"]


@pytest.mark.parametrize(
    ("call", "failure", "at"),
    [
        ("rows", _lost_statement(ConnectionResetError("connection reset")), "dedicated shard 9"),
        (
            "insert_placed",
            _lost_statement(ConnectionResetError("connection reset")),
            "pooled shard 1",
        ),
        (
            "drop_database",
            _lost_statement(ConnectionResetError("connection reset")),
            "a service of warehouse acme-wh",
        ),
        # A replica that lost its Keeper session during the drop.
        (
            "drop_database",
            server_error("Session expired", code=999),
            "a service of warehouse acme-wh",
        ),
        (
            "forget_backups",
            _lost_statement(ConnectionResetError("connection reset")),
            "the backups of shard 9",
        ),
        # The lease store the backups' lease is taken from, down with Postgres.
        (
            "forget_backups",
            _lease_store_down(pg.PostgresUnavailableError("Postgres did not answer")),
            "the backups of shard 9",
        ),
    ],
)
async def test_a_dedicated_shard_that_cannot_answer_at_its_drop_waits(
    world: _World, call: str, failure: Exception, at: str, caplog: pytest.LogCaptureFixture
) -> None:
    """Fails when the dedicated shard, the keeper, the warehouse's service or the shard's
    backups cannot answer after the keeper's first read and fail the step, which counts a
    round: a replica that restarts during the database drop would leave the deletion stuck
    after three passes, though the same keeper not answering its first read is a wait. Or
    when the log line names another place than the one that did not answer. The step runs
    again from the start once it answers."""
    if call == "rows":
        world.down = {9: failure}
    else:
        world.fails[call] = failure
    record = _record("content_shards", content={"org_id": 7})
    with caplog.at_level("WARNING", logger=odc.log.name):
        assert await odc.shard_step(record, _ample) is False
    assert f"waits for {at}, which cannot answer now: " in caplog.text
    assert not [c for c in world.calls if c[0] == "forget_org"]
    world.down, world.fails = {}, {}
    world.calls.clear()
    assert await odc.shard_step(record, _ample) is True
    assert ("drop_database", "acme-wh", "acme_db") in world.calls


_BUCKET = "https://backups.example/"


@pytest.mark.parametrize(
    "failure",
    [
        ClientError({"Error": {"Code": "AccessDenied", "Message": "Access Denied"}}, "ListObjects"),
        RuntimeError("the backup store kept 1 object(s) of shard 9"),
        # botocore's TLS, proxy and timeout errors are OSErrors, which `store_wide` reads as
        # a dropped connection; its refused or unresolved connect is not.
        SSLError(endpoint_url=_BUCKET, error="certificate verify failed"),
        ProxyConnectionError(proxy_url="http://proxy.example:3128", error="refused"),
        ReadTimeoutError(endpoint_url=_BUCKET),
        EndpointConnectionError(endpoint_url=_BUCKET),
        ConnectionClosedError(endpoint_url=_BUCKET),
    ],
)
async def test_a_dedicated_shards_backups_whose_bucket_fails_fail_the_step_naming_them(
    world: _World, failure: Exception, caplog: pytest.LogCaptureFixture
) -> None:
    """Fails when a failure of the bucket a dedicated shard's backups are in is taken for a
    wait: a bucket's TLS or proxy configuration that every pass meets again would keep the
    deletion waiting for good, never stuck. Or when its log line names the warehouse's
    service, which an operator would then check in place of the bucket."""
    world.fails["forget_backups"] = failure
    with caplog.at_level("WARNING", logger=odc.log.name):
        with pytest.raises(type(failure)):
            await odc.shard_step(_record("content_shards", content={"org_id": 7}), _ample)
    assert "org 'acme' fails on the backups of shard 9: " in caplog.text
    assert "warehouse acme-wh" not in caplog.text
    assert not [c for c in world.calls if c[0] == "forget_org"]


async def test_a_dedicated_drop_the_service_refuses_fails_the_step(
    world: _World, caplog: pytest.LogCaptureFixture
) -> None:
    """Fails when a drop the service answers with a refusal, which every pass meets again,
    is taken for a wait, or when no log line names the warehouse, which the round's reason,
    the error's own text, does not."""
    world.fails["drop_database"] = server_error("Not enough privileges", code=497)
    with caplog.at_level("WARNING", logger=odc.log.name):
        with pytest.raises(type(world.fails["drop_database"])):
            await odc.shard_step(_record("content_shards", content={"org_id": 7}), _ample)
    assert "org 'acme' fails on a service of warehouse acme-wh: " in caplog.text
    assert "Not enough privileges" in caplog.text
    assert not [c for c in world.calls if c[0] in ("forget_backups", "forget_org")]


async def test_a_database_drop_clickhouse_still_runs_is_waited_for_and_not_sent_again(
    world: _World, caplog: pytest.LogCaptureFixture
) -> None:
    """A drop the client stopped waiting for runs on in ClickHouse, and a second one returns
    at once, since the database has left the catalog. Fails when the step sends that second
    drop, then deletes the backups, records the database dropped and forgets the org while
    ClickHouse still removes its tables. The step goes on once ClickHouse no longer drops
    it."""
    world.dropping = [True]
    record = _record("content_shards", content={"org_id": 7})
    with caplog.at_level("WARNING", logger=odc.log.name):
        assert await odc.shard_step(record, _ample) is False
    assert ("dropping", "acme-wh", "acme_db") in world.calls
    sent = ("drop_database", "forget_backups", "forget_org")
    assert not [c for c in world.calls if c[0] in sent]
    assert record.dropped_at is None
    assert (
        "org 'acme' waits for ClickHouse to finish dropping shard 9's database "
        "(query id loom-org-delete-drop:acme_db)" in caplog.text
    )
    world.calls.clear()
    assert await odc.shard_step(record, _ample) is True
    assert [c for c in world.calls if c[0] == "drop_database"] == [
        ("drop_database", "acme-wh", "acme_db")
    ]


async def test_a_drop_that_returned_while_clickhouse_still_drops_the_database_is_a_wait(
    world: _World, caplog: pytest.LogCaptureFixture
) -> None:
    """A drop that returned can be the client's resend, which another replica answered at
    once while the first drop still runs. Fails when the step trusts it and deletes the
    backups, records the database dropped and forgets the org while ClickHouse still removes
    its tables."""
    world.dropping = [False, True]
    record = _record("content_shards", content={"org_id": 7})
    with caplog.at_level("WARNING", logger=odc.log.name):
        assert await org_delete._content_shards(org_delete._Pass([record], 600, NOW)) == 1
    assert [c[0] for c in world.calls if c[0] in ("dropping", "drop_database")] == [
        "dropping",
        "drop_database",
        "dropping",
    ]
    assert not [c for c in world.calls if c[0] in ("forget_backups", "forget_org")]
    assert (record.rounds, record.dropped_at) == (0, None)
    assert "waits for ClickHouse to finish dropping shard 9's database" in caplog.text


@pytest.mark.parametrize(
    ("failure", "waits"),
    [
        # The service does not answer now: no drop is sent, and the org waits.
        (_lost_statement(ConnectionResetError("connection reset")), True),
        # A refusal every pass meets again, such as a missing grant, counts a round.
        (server_error("Not enough privileges", code=497), False),
    ],
)
async def test_a_read_of_the_drop_that_fails_before_it_sends_no_drop(
    world: _World, failure: Exception, waits: bool, caplog: pytest.LogCaptureFixture
) -> None:
    """Fails when a read that fails before the drop sends the drop anyway, which could be a
    second one while the first still runs, or when its failure is not judged as the
    service's (`_reaching`): a service that cannot answer now would count a round, and a
    refusal would be waited on for good."""
    world.dropping = [failure]
    record = _record("content_shards", content={"org_id": 7})
    with caplog.at_level("WARNING", logger=odc.log.name):
        left = await org_delete._content_shards(org_delete._Pass([record], 600, NOW))
    assert (left, record.rounds) == ((1, 0) if waits else (0, 1))
    assert not [c for c in world.calls if c[0] in ("drop_database", "forget_org")]
    said = "waits for" if waits else "fails on"
    assert f"org 'acme' {said} a service of warehouse acme-wh" in caplog.text


async def test_a_read_that_fails_after_a_failed_drop_raises_its_own_error_from_the_drops(
    world: _World,
) -> None:
    """Fails when the read's failure hides the drop's, which the traceback then cannot show,
    or when the drop's error is raised in place of the read's, which `_reaching` judges."""
    cut = BackendTimeoutError(
        "ClickHouse ddl statement exceeded 300 s", statement_class="ddl", timeout_s=300
    )
    refused = server_error("Not enough privileges", code=497)
    world.fails["drop_database"] = cut
    world.dropping = [False, refused]
    with pytest.raises(type(refused)) as raised:
        await odc._still_dropping("acme-wh", "acme_db")  # type: ignore[arg-type]
    assert raised.value is refused and raised.value.__context__ is cut


@pytest.mark.parametrize(
    "failure",
    [
        # The client's own cut at its DDL deadline, which ends only its wait.
        BackendTimeoutError(
            "ClickHouse ddl statement exceeded 300 s", statement_class="ddl", timeout_s=300
        ),
        # A resend under the query id of a drop ClickHouse still runs.
        server_error("Query with id = loom-org-delete-drop:acme_db is already running", code=216),
        _lost_statement(ConnectionResetError("connection reset")),
    ],
)
async def test_a_drop_that_failed_while_clickhouse_still_runs_it_is_a_wait_not_a_round(
    world: _World, failure: Exception, caplog: pytest.LogCaptureFixture
) -> None:
    """Fails when a drop that failed while ClickHouse still runs it counts a round: three
    passes of a large database's drop would leave the deletion stuck, though ClickHouse
    finishes it."""
    world.fails["drop_database"] = failure
    world.dropping = [False, True]
    record = _record("content_shards", content={"org_id": 7})
    with caplog.at_level("INFO", logger=odc.log.name):
        assert await org_delete._content_shards(org_delete._Pass([record], 600, NOW)) == 1
    assert (record.rounds, record.step) == (0, "content_shards")
    assert [c for c in world.calls if c[0] == "dropping"] == [
        ("dropping", "acme-wh", "acme_db")
    ] * 2
    assert "org 'acme' waits for ClickHouse to finish dropping shard 9's database" in caplog.text
    assert "fails on a service of warehouse acme-wh" not in caplog.text


async def test_a_drop_that_failed_and_that_clickhouse_no_longer_runs_fails_the_step(
    world: _World, caplog: pytest.LogCaptureFixture
) -> None:
    """A timeout alone is no wait: only ClickHouse's own listing tells a drop still under
    way from one that ended or was killed. Fails when such a drop counts no round, so a drop
    that fails at every pass would hold the deletion for good, never stuck."""
    world.fails["drop_database"] = BackendTimeoutError(
        "ClickHouse ddl statement exceeded 300 s", statement_class="ddl", timeout_s=300
    )
    record = _record("content_shards", content={"org_id": 7})
    with caplog.at_level("WARNING", logger=odc.log.name):
        for rounds in (1, 2, 3):
            assert await org_delete._content_shards(org_delete._Pass([record], 600, NOW)) == 0
            assert record.rounds == rounds
    assert record.step == org_deletions.STUCK
    assert record.cursor is not None and set(record.cursor) == {"failed"}
    assert "org 'acme' fails on a service of warehouse acme-wh: " in caplog.text


async def test_a_backup_lease_lost_while_the_backups_are_deleted_is_a_wait_not_a_round(
    world: _World, caplog: pytest.LogCaptureFixture
) -> None:
    """A lease is lost when the lease store does not answer its renewals until its deadline,
    or another holder took it after that, as a backup look does. Fails when that counts a
    round: both clear by themselves, and a lease store down with Postgres for half the
    lease's TTL inside one deletion would count toward leaving it stuck."""
    world.fails["forget_backups"] = leases.LeaseLost("content-backup:9")
    record = _record("content_shards", content={"org_id": 7})
    with caplog.at_level("WARNING", logger=odc.log.name):
        assert await org_delete._content_shards(org_delete._Pass([record], 600, NOW)) == 1
    assert (record.rounds, record.step) == (0, "content_shards")
    assert not [c for c in world.calls if c[0] == "forget_org"]
    assert "org 'acme' waits for the backups of shard 9: lease content-backup:9 lost" in caplog.text
    world.fails.clear()
    assert await org_delete._content_shards(org_delete._Pass([record], 600, NOW)) == 0
    assert record.step == org_deletions.ERASE


@pytest.mark.parametrize(
    ("cloud", "backups_done", "cached", "drops", "done"),
    [
        ("", False, (2, 0), True, False),  # its service still backs the shard up
        ("svc-1", False, (2, 0), True, True),  # a ClickHouse Cloud service's backups are its own
        ("", True, (2, 10), True, False),  # a replica still caches bytes
        ("", True, (0, 0), False, False),  # a read that names no replica
        # A replica that does not answer: the read fails, and the step waits with no round
        # counted and the database in place.
        ("", True, ConnectionError("replica 2 did not answer"), False, False),
        ("", True, (2, 0), True, True),
    ],
)
async def test_the_step_holds_until_backups_and_caches_are_gone(
    world: _World,
    cloud: str,
    backups_done: bool,
    cached: tuple[int, int] | Exception,
    drops: bool,
    done: bool,
) -> None:
    world.warehouses["acme-wh"] = Warehouse(
        "acme-wh", OWN_WH.writer, OWN_WH.search, cloud_service=cloud
    )
    world.cloud["svc-1"] = (24.0, 48.0)
    world.backups_left, world.cached = backups_done, cached
    record = _record("content_shards", content={"org_id": 7})
    assert await odc.shard_step(record, _ample) is done
    assert (("drop_database", "acme-wh", "acme_db") in world.calls) is drops
    assert (("forget_backups", 9) in world.calls) is (drops and cloud == "")
    assert (record.dropped_at is not None) is done
    assert any(c[0] == "forget_org" for c in world.calls) is done


@pytest.mark.parametrize(
    ("call", "failure", "waits"),
    [
        # A login, a grant or a cluster name the service refuses: every pass meets it again.
        ("drop_cache", server_error("Authentication failed", code=516), False),
        ("drop_cache", server_error("Not enough privileges", code=497), False),
        ("cached_bytes", server_error("Not enough privileges", code=497), False),
        (
            "drop_cache",
            server_error("Requested cluster not found", code=CLUSTER_DOESNT_EXIST),
            False,
        ),
        # A replica that did not finish the drop in the time given, the client's own cut, a
        # replica or service that does not answer, and a state that clears by itself.
        (
            "drop_cache",
            server_error("Distributed DDL task is not finished on 1 of 2 hosts", code=159),
            True,
        ),
        ("drop_cache", BackendTimeoutError("the statement ran past its deadline"), True),
        ("cached_bytes", server_error("All connection tries failed", code=279), True),
        ("cached_bytes", _lost_statement(ConnectionResetError("connection reset")), True),
        ("drop_cache", server_error("Session expired", code=999), True),
        ("drop_cache", server_error("Too many simultaneous queries", code=202), True),
    ],
)
async def test_a_connected_services_cache_failure_waits_only_while_it_cannot_answer_now(
    world: _World,
    call: str,
    failure: Exception,
    waits: bool,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Fails when a connected service's refusal, such as a rotated password, a missing grant
    or a cluster name it does not define, is taken for a wait: the deletion would wait on it
    at every pass for good, with no round and never stuck, where the same refusal at the
    connect fails the step. Or when a replica that did not finish or answer, or a state that
    clears by itself, such as a lost Keeper session in the drop `ON CLUSTER` or too many
    queries, fails the step and counts a round. No database drops either way."""
    if call == "cached_bytes":
        world.cached = failure
    else:
        world.fails[call] = failure
    record = _record("content_shards", content={"org_id": 7})
    with caplog.at_level("WARNING", logger=odc.log.name):
        if waits:
            assert await odc.shard_step(record, _ample) is False
        else:
            with pytest.raises(type(failure)):
                await odc.shard_step(record, _ample)
    assert ("org 'acme' fails on a service of warehouse acme-wh: " in caplog.text) is not waits
    assert not [c for c in world.calls if c[0] in ("drop_database", "forget_org")]


@pytest.mark.parametrize("cluster", ["", "default"])
async def test_a_cloud_warehouse_with_no_cluster_set_waits_for_one(
    world: _World, monkeypatch: pytest.MonkeyPatch, cluster: str
) -> None:
    """A ClickHouse Cloud service's endpoint balances over its replicas. Fails when the
    step takes the replica one read reaches for the service's cache with no cluster set,
    or drops the org's database before it finds it cannot read the cache."""
    monkeypatch.setattr(settings, "ch_cluster", cluster)
    world.warehouses["acme-wh"] = Warehouse(
        "acme-wh", OWN_WH.writer, OWN_WH.search, cloud_service="svc-1"
    )
    world.cloud["svc-1"] = (24.0, 48.0)
    record = _record("content_shards", content={"org_id": 7})
    assert await odc.shard_step(record, _ample) is bool(cluster)
    sent = [c[0] for c in world.calls if c[0] in ("drop_cache", "drop_database")]
    assert sent == (["drop_cache"] * 2 + ["drop_database"] + ["drop_cache"] * 2 if cluster else [])


@pytest.mark.parametrize("warehouse", ["pool", "acme-wh"])
async def test_backups_expire_after_the_longest_retention_of_a_cloud_service_that_held_the_org(
    world: _World, warehouse: str
) -> None:
    """A Cloud service keeps its backups for its own retention, which may pass two backup
    windows. Fails when `backups_expire_at`, after which `loom doctor` names the services
    for deletion, comes before a Cloud backup of a pooled warehouse or of the org's own
    that held the org's rows expired."""
    held = world.warehouses[warehouse]
    world.warehouses[warehouse] = dataclasses.replace(held, cloud_service="p")
    world.cloud["p"] = (24.0, 30 * 24.0)  # 30 days of daily backups
    record = _record("content_shards", content={"org_id": 7})
    assert await odc.shard_step(record, _ample) is True
    assert record.backups_expire_at == NOW + timedelta(days=31)
    # Two backup windows when every Cloud retention is shorter.
    world.cloud["p"] = (24.0, 24.0)
    record = _record("content_shards", content={"org_id": 7})
    assert await odc.shard_step(record, _ample) is True
    window = timedelta(days=2 * settings.content_backup_window_days)
    assert record.backups_expire_at == NOW + window


@pytest.mark.parametrize(
    "configured", [(24.0, 90 * 24.0), clickhouse_cloud.CloudApiError("429 Too Many Requests")]
)
async def test_another_orgs_dedicated_warehouse_does_not_set_the_backup_expiry(
    world: _World, configured: tuple[float, float] | Exception
) -> None:
    """A dedicated warehouse holds only its org's shards. Fails when another org's Cloud
    service, its retention or a refused read of its configuration, delays this org's
    `backups_expire_at` or holds its step."""
    world.shards[5] = Shard(5, "dedicated", "beta", "beta-wh", "beta_db", "", 0)
    world.warehouses["beta-wh"] = Warehouse(
        "beta-wh", "w.beta:9440", "w.beta:9440", cloud_service="b"
    )
    world.cloud["b"] = configured
    record = _record("content_shards", content={"org_id": 7})
    assert await odc.shard_step(record, _ample) is True
    window = timedelta(days=2 * settings.content_backup_window_days)
    assert record.backups_expire_at == NOW + window


async def test_a_cloud_configuration_not_read_holds_the_step_before_any_drop(
    world: _World,
) -> None:
    world.warehouses["pool"] = Warehouse("pool", "w.pool:9440", "w.pool:9440", cloud_service="p")
    world.cloud["p"] = clickhouse_cloud.CloudApiError("the API did not answer")
    record = _record("content_shards", content={"org_id": 7})
    assert await odc.shard_step(record, _ample) is False
    assert record.dropped_at is None and record.backups_expire_at is None
    assert world.calls == []


async def test_a_cell_with_no_pooled_shard_keeps_no_dedicated_ids_and_drops_nothing(
    world: _World,
) -> None:
    world.shards = {9: OWN}
    world.places = {9: [12]}
    with pytest.raises(RuntimeError, match="no pooled content shard"):
        await odc.shard_step(_record("content_shards", content={"org_id": 7}), _ample)
    assert world.calls == []


async def test_doctor_names_a_dropped_warehouse_past_its_backups_while_it_answers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    expired = NOW - timedelta(days=1)
    warehouses = [
        {"name": "up", "services": ["w.up:9440"], "cloud_service": "svc-1"},
        {"name": "gone", "services": ["w.gone:9440"], "cloud_service": ""},
        {"name": "none", "services": []},
    ]

    async def dropped() -> list[tuple[str, datetime, list[dict[str, Any]]]]:
        return [("acme", expired, warehouses)]

    class Client:
        def __init__(self, endpoint: str) -> None:
            self.endpoint = endpoint

        async def query_one(self, sql: str) -> dict[str, int]:
            if "gone" in self.endpoint:
                raise ConnectionError("no such host")
            return {"one": 1}

    async def endpoint_client(endpoint: str) -> Client:
        return Client(endpoint)

    monkeypatch.setattr(org_deletions, "dropped_warehouses", dropped)
    monkeypatch.setattr(content_directory, "endpoint_client", endpoint_client)
    [(level, text)] = await odc.findings()
    assert level == content_backups.WARN
    assert "warehouse up of deleted org acme" in text and "ClickHouse Cloud service svc-1" in text
    assert expired.isoformat() in text


async def test_doctor_probes_every_dropped_warehouse_side_by_side(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the dropped warehouses are probed one after another: deleted orgs
    accumulate, each service that no longer answers takes its whole `_PROBE_S`, and the
    doctor's line, under its own cap, ends up not checked."""
    expired = NOW - timedelta(days=1)
    warehouses = [
        {"name": f"wh{i}", "services": [f"w{i}:9440"], "cloud_service": ""} for i in range(6)
    ]
    barrier = asyncio.Barrier(len(warehouses))

    async def dropped() -> list[tuple[str, datetime, list[dict[str, Any]]]]:
        return [("acme", expired, warehouses[:3]), ("beta", expired, warehouses[3:])]

    class Client:
        async def query_one(self, sql: str) -> dict[str, int]:
            await barrier.wait()  # it answers once every probe is under way
            return {"one": 1}

    async def endpoint_client(endpoint: str) -> Client:
        return Client()

    monkeypatch.setattr(org_deletions, "dropped_warehouses", dropped)
    monkeypatch.setattr(content_directory, "endpoint_client", endpoint_client)
    async with asyncio.timeout(2):
        found = await odc.findings()
    named = [text.split(" holds")[0] for _, text in found]
    assert named == [
        f"warehouse wh{i} of deleted org {'acme' if i < 3 else 'beta'}" for i in range(6)
    ]


@pytest.mark.parametrize(
    ("found", "lines"),
    [
        (
            [],
            [
                (
                    "deleted_org_warehouses",
                    doctor.PASS,
                    "no deleted org's warehouse is left to delete",
                )
            ],
        ),
        (
            [(content_backups.WARN, "warehouse up of deleted org acme ...")],
            [("deleted_org_warehouses", doctor.WARN, "warehouse up of deleted org acme ...")],
        ),
        (RuntimeError("loom.org_deletions not read"), None),
    ],
)
def test_the_doctor_reads_dropped_warehouses_on_a_line_of_their_own(
    monkeypatch: pytest.MonkeyPatch, found: Any, lines: Any
) -> None:
    """Fails when a failed read of the deletions, or a probe that raises, takes another
    doctor line with it, such as `content_backups`, whose FAIL findings it would hide."""
    closed: list[bool] = []

    async def findings() -> list[tuple[str, str]]:
        if isinstance(found, Exception):
            raise found
        return list(found)

    async def close_pool() -> None:
        closed.append(True)

    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(pg, "close_pool", close_pool)
    monkeypatch.setattr(odc, "findings", findings)
    got = doctor._deleted_org_warehouse_checks()
    if lines is None:
        [(name, grade, detail)] = got
        assert (name, grade) == ("deleted_org_warehouses", doctor.WARN)
        assert detail.startswith("not checked: ") and detail.endswith("RuntimeError")
    else:
        assert got == lines
    assert closed == [True]
    monkeypatch.setattr(pg, "enabled", lambda: False)
    assert doctor._deleted_org_warehouse_checks() == []


class _Service:
    """A warehouse service's client: the statements it got, and a cluster it does not
    know when `unknown`."""

    def __init__(self, unknown: bool = False) -> None:
        self.sent: list[tuple[str, Any, Any]] = []
        self.unknown = unknown
        self.rows: list[dict[str, int]] = [{"replicas": 3, "cached": 0}]  # what reads answer

    def _check(self, sql: str) -> None:
        if self.unknown and ("ON CLUSTER" in sql or "clusterAllReplicas" in sql):
            raise server_error("Requested cluster 'default' not found", CLUSTER_DOESNT_EXIST)

    async def execute(self, sql: str, settings: Any = None) -> None:
        self.sent.append((sql, None, settings))
        self._check(sql)

    async def query_all(self, sql: str, params: Any, settings: Any) -> list[dict[str, int]]:
        self.sent.append((sql, params, settings))
        self._check(sql)
        return self.rows


@pytest.mark.parametrize("cluster", ["default", ""])
async def test_the_cache_statements_read_every_replica_of_the_cluster(
    monkeypatch: pytest.MonkeyPatch, cluster: str
) -> None:
    monkeypatch.setattr(settings, "ch_cluster", cluster)
    c = _Service()
    await org_content.drop_cache(c, 60.0)  # type: ignore[arg-type]
    assert await org_content.cached_bytes(c) == (3, 0)  # type: ignore[arg-type]
    (drop, _, _), (read, params, sent) = c.sent
    assert drop.endswith(
        "SYSTEM DROP FILESYSTEM CACHE" + (" ON CLUSTER `default`" if cluster else "")
    )
    assert ("clusterAllReplicas({cluster:String}" in read) is bool(cluster)
    assert params == ({"cluster": cluster} if cluster else {})
    assert sent == {"skip_unavailable_shards": 0}


async def test_a_database_drop_runs_under_its_own_query_id_with_no_limit_on_the_server() -> None:
    """Fails when the drop runs under a server limit, which ends only the statement while
    ClickHouse goes on removing the tables where no system table shows it, or under a query
    id `dropping` does not read."""
    c = _Service()
    await org_content.drop_database(c, "acme_db")  # type: ignore[arg-type]
    assert c.sent == [
        (
            "/* content:org_delete_drop */ DROP DATABASE IF EXISTS acme_db SYNC",
            None,
            {"max_execution_time": 0, "query_id": "loom-org-delete-drop:acme_db"},
        )
    ]


@pytest.mark.parametrize("cluster", ["default", ""])
@pytest.mark.parametrize(
    ("rows", "dropping"),
    [
        ([{"running": 0, "queued": 0}], False),
        ([], False),
        ([{"running": 1, "queued": 0}], True),
        # The drop ended, killed or past a limit, while a reader still holds a table.
        ([{"running": 0, "queued": 2}], True),
        # A removal that failed, queued again a few seconds ahead.
        ([{"running": 0, "queued": 1}], True),
    ],
)
async def test_a_drop_is_read_on_every_replica_by_its_query_id_and_its_due_tables(
    monkeypatch: pytest.MonkeyPatch, cluster: str, rows: list[dict[str, int]], dropping: bool
) -> None:
    """Fails when the read misses a replica the drop still runs on or a table it left queued
    for removal, a removal that failed and was queued again a few seconds ahead among them,
    or counts a table due more than a minute ahead, as a shard's migrations queue the tables
    they drop for the server's delay before removal: the step would wait that long with no
    drop under way."""
    monkeypatch.setattr(settings, "ch_cluster", cluster)
    c = _Service()
    c.rows = rows
    assert await org_content.dropping(c, "acme_db") is dropping  # type: ignore[arg-type]
    [(read, params, sent)] = c.sent
    assert "system.processes WHERE query_id = {query_id:String}" in read
    assert (
        "system.dropped_tables WHERE database = {database:String} "
        "AND table_dropped_time <= now() + 60" in read
    )
    assert ("clusterAllReplicas({cluster:String}" in read) is bool(cluster)
    assert params == {
        "query_id": "loom-org-delete-drop:acme_db",
        "database": "acme_db",
        **({"cluster": cluster} if cluster else {}),
    }
    assert sent == {"skip_unavailable_shards": 0}


@pytest.mark.parametrize("cluster", ["default", ""])
async def test_a_cache_drop_on_a_cluster_waits_for_its_replicas_at_most_the_time_given(
    monkeypatch: pytest.MonkeyPatch, cluster: str
) -> None:
    """Fails when the drop `ON CLUSTER` waits for a replica that is down for the server's
    `distributed_ddl_task_timeout` rather than fail within the org's share of the pass, or
    when `max_execution_time` fires first, whose error does not say a replica did not finish
    (tests/integration/test_org_delete_content_pg.py runs it with a replica down; `execute`
    gives the statement its output mode)."""
    monkeypatch.setattr(settings, "ch_cluster", cluster)
    c = _Service()
    for wait_s, bound in ((7.9, 7), (0.2, 1)):
        c.sent.clear()
        await org_content.drop_cache(c, wait_s)  # type: ignore[arg-type]
        [(_, _, sent)] = c.sent
        bounds = {
            "distributed_ddl_task_timeout": bound,
            "max_execution_time": bound + 3,
        }
        assert sent == (bounds if cluster else None)


@pytest.mark.parametrize(
    ("ddl_s", "wait_s", "bound"), [(300.0, 700.0, 297), (11.0, 10.0, 8), (0.0, 700.0, 297)]
)
async def test_a_cache_drop_s_bound_ends_inside_the_client_s_own_cut(
    monkeypatch: pytest.MonkeyPatch, ddl_s: float, wait_s: float, bound: int
) -> None:
    """Fails when the drop `ON CLUSTER` waits for the replicas past the client's deadline
    for a DDL statement, or with none set past the driver's read timeout: the client then
    cuts it with an error that names no replica, or the driver sends it again as a dropped
    connection (tests/integration/test_org_delete_content_pg.py runs it with a replica
    down)."""
    monkeypatch.setattr(settings, "ch_cluster", "default")
    monkeypatch.setattr(settings, "ch_timeout_ddl_s", ddl_s)
    monkeypatch.setattr(settings, "ch_timeout_read_s", 30.0)
    monkeypatch.setattr(settings, "ch_timeout_write_s", 60.0)
    c = _Service()
    await org_content.drop_cache(c, wait_s)  # type: ignore[arg-type]
    [(_, _, sent)] = c.sent
    assert sent["distributed_ddl_task_timeout"] == bound
    assert sent["max_execution_time"] == bound + 3


async def test_a_cluster_the_service_does_not_know_fails_rather_than_read_one_replica(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when an unknown cluster name falls back to the connected replica alone, which
    would report a three-replica service's caches empty from one of them."""
    monkeypatch.setattr(settings, "ch_cluster", "default")
    c = _Service(unknown=True)
    with pytest.raises(Exception) as dropped:
        await org_content.drop_cache(c, 60.0)  # type: ignore[arg-type]
    with pytest.raises(Exception) as read:
        await org_content.cached_bytes(c)  # type: ignore[arg-type]
    assert error_code(dropped.value) == error_code(read.value) == CLUSTER_DOESNT_EXIST
    assert len(c.sent) == 2

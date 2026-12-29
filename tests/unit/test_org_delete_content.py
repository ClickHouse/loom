"""An org deletion's steps on content shards (`server/erasure/app/org_delete_content.py`,
docs/architecture/content-shards.md#deleting-an-org), on fakes: the content key step, the
content shard step and `loom doctor`'s dropped warehouses. The real statements are in
tests/integration/test_org_delete_content_pg.py."""

from __future__ import annotations

import contextlib
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from server.core import content_directory, content_placement, election_fence
from server.core.content_directory import Entry, Shard, ShardRange, Warehouse
from server.core.content_placement import Placed
from server.erasure.app import org_delete_content as odc
from server.erasure.store import org_content, org_deletions, org_scope
from server.erasure.store.org_deletions import Deletion
from server.knowledge.app import content_backups, content_erasure, content_writer
from server.settings import settings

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
# The org's second namespace, on its dedicated shard 9, mid-move to dedicated shard 10.
OPS = Entry(
    org="acme",
    namespace="ops",
    org_id=7,
    ns_id=12,
    shards=(ShardRange(0, 1, 9),),
    state="dropping",
    generation=2,
    writer_buckets=2,
    target=(ShardRange(0, 1, 10),),
)
POOLED = Shard(1, "pooled", "", "pool", "c1", "", 0)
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
        self.cached = (2, 0)  # replicas read, cached bytes
        self.backups_left = True
        self.saved: list[Deletion] = []


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> _World:
    w = _World()

    async def org_places(org: str) -> tuple[int | None, dict[int, list[int]]]:
        return w.org_id, dict(w.places) if w.org_id is not None else {}

    async def org_entries(org: str, names: Any = None) -> list[Entry]:
        return list(w.entries)

    @contextlib.asynccontextmanager
    async def leases(org: str, ns: str, buckets: Any, *, entry: Any = None) -> AsyncIterator[None]:
        w.calls.append(("leases", ns, list(buckets)))
        yield None

    async def mark_dropping(entry: Entry, shards: Any = None) -> None:
        w.calls.append(("mark_dropping", entry.namespace, list(shards)))

    @contextlib.asynccontextmanager
    async def writing() -> AsyncIterator[str]:
        yield "w"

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
        return {n: p for n, p in w.placed.get(c, {}).items() if n in ns_ids}

    async def insert(c: int, placed: list[Placed]) -> None:
        w.calls.append(("insert_placed", c, placed))
        if w.keeps:
            w.placed.setdefault(c, {}).update({p.ns_id: p for p in placed})

    async def drop_database(c: str, database: str) -> None:
        w.calls.append(("drop_database", c, database))

    async def forget_dropped(shard: Shard, c: str) -> bool:
        w.calls.append(("forget_backups", shard.shard))
        return w.backups_left

    async def service_clients(warehouse: Warehouse) -> list[str]:
        return list(dict.fromkeys((warehouse.writer, warehouse.search)))

    async def drop_cache(c: str) -> None:
        w.calls.append(("drop_cache", c))

    async def cached_bytes(c: str) -> tuple[int, int]:
        return w.cached

    async def forget_org(org: str, org_id: int, names: Any, limit: int) -> None:
        w.calls.append(("forget_org", org, org_id, list(names)))

    monkeypatch.setattr(content_directory, "org_places", org_places)
    monkeypatch.setattr(content_directory, "org_entries", org_entries)
    monkeypatch.setattr(content_directory, "writing", writing)
    monkeypatch.setattr(content_directory, "set_state", set_state)
    monkeypatch.setattr(content_directory, "registry", registry)
    monkeypatch.setattr(content_directory, "writer_client", writer_client)
    monkeypatch.setattr(content_directory, "warehouse_client", warehouse_client)
    monkeypatch.setattr(content_directory, "service_clients", service_clients)
    monkeypatch.setattr(content_directory, "forget_org", forget_org)
    monkeypatch.setattr(content_writer, "operation_leases", leases)
    monkeypatch.setattr(content_erasure, "mark_dropping", mark_dropping)
    monkeypatch.setattr(election_fence, "transaction", transaction)
    monkeypatch.setattr(org_scope, "delete_content_keys", delete_content_keys)
    monkeypatch.setattr(org_deletions, "save", save)
    monkeypatch.setattr(org_deletions, "clock", clock)
    monkeypatch.setattr(content_placement, "rows", rows)
    monkeypatch.setattr(content_placement, "insert", insert)
    monkeypatch.setattr(org_content, "drop_database", drop_database)
    monkeypatch.setattr(org_content, "drop_cache", drop_cache)
    monkeypatch.setattr(org_content, "cached_bytes", cached_bytes)
    monkeypatch.setattr(content_backups, "forget_dropped", forget_dropped)
    monkeypatch.setattr(settings, "cell_number", 3)
    return w


def _record(step: str = "content_keys", **kw: Any) -> Deletion:
    return Deletion(org="acme", stop_from=NOW, d_s=0.0, step=step, **kw)


async def test_the_key_step_stops_every_namespace_then_deletes_the_keys_in_one_commit(
    world: _World,
) -> None:
    """Fails when a namespace can still write or be read when its keys go, when the keys,
    the content id and the step land in different transactions, or when a run again moves
    `unreadable_at`."""
    record = _record()
    await odc.key_step(record)
    assert world.calls == [
        ("leases", "team", [0, 1, 2, 3]),
        ("mark_dropping", "team", [1]),
        ("set_state", "team", "dropping"),
        # Already `dropping`: the directory row is left as it is; a move's target turns too.
        ("leases", "ops", [0, 1]),
        ("mark_dropping", "ops", [9, 10]),
        ("begin",),
        ("delete_content_keys", "acme"),
        ("save", "pg", True),
        ("commit",),
    ]
    assert record.content == {"org_id": 7} and record.unreadable_at == NOW
    assert record.step == "pg" and record.cursor is None
    # A run again (a count that found rows sends the org back) keeps the first time.
    record.step, record.unreadable_at = "content_keys", NOW - timedelta(days=1)
    await odc.key_step(record)
    assert record.unreadable_at == NOW - timedelta(days=1)


async def test_an_org_with_no_content_namespace_deletes_its_keys_and_keeps_no_id(
    world: _World,
) -> None:
    world.org_id, world.entries = None, []
    record = _record()
    await odc.key_step(record)
    assert world.calls == [
        ("begin",),
        ("delete_content_keys", "acme"),
        ("save", "pg", True),
        ("commit",),
    ]
    assert record.content is None and record.unreadable_at is None
    # Its shard step has nothing to do.
    assert await odc.shard_step(record) is True and world.calls[-1] == ("commit",)


async def test_the_shard_step_waits_for_the_masking_pass_on_a_pooled_shard(world: _World) -> None:
    """Fails when a dedicated database is dropped, or a directory row deleted, while a
    pooled shard still holds a namespace of the org."""
    world.placed[1][11] = Placed(7, 11, 2, "dropping", 0, "acme", "team")
    record = _record("content_shards", content={"org_id": 7})
    assert await odc.shard_step(record) is False
    assert world.calls == []


async def test_a_dedicated_shard_keeps_its_ids_before_its_database_and_backups_go(
    world: _World,
) -> None:
    """Fails when a dedicated database is dropped before a pooled shard keeps its
    namespaces' ids, when the warehouse's caches are not read back empty, or when the
    directory rows go before the deletion records its warehouses and times."""
    record = _record("content_shards", content={"org_id": 7})
    assert await odc.shard_step(record) is True
    kept = Placed(7, 12, 3, "dropped", 3, "", "")
    assert world.calls == [
        ("insert_placed", 1, [kept]),
        ("drop_database", "acme-wh", "acme_db"),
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
    assert await odc.shard_step(record) is True
    assert world.calls == [
        ("save", "content_shards", False),
        ("forget_org", "acme", 7, ["acme-wh"]),
    ]
    assert record.backups_expire_at == later


async def test_a_shard_whose_ids_are_kept_already_is_not_written_again(world: _World) -> None:
    world.placed[1][12] = Placed(7, 12, 3, "dropped", 3, "", "")
    assert await odc.shard_step(_record("content_shards", content={"org_id": 7})) is True
    assert not [c for c in world.calls if c[0] == "insert_placed"]


async def test_a_keeper_that_does_not_read_its_ids_back_stops_the_drop(world: _World) -> None:
    world.keeps = False
    with pytest.raises(RuntimeError, match="did not take"):
        await odc.shard_step(_record("content_shards", content={"org_id": 7}))
    assert not [c for c in world.calls if c[0] == "drop_database"]


@pytest.mark.parametrize(
    ("cloud", "backups_done", "cached", "done"),
    [
        ("", False, (2, 0), False),  # its service still backs the shard up
        ("svc-1", False, (2, 0), True),  # a ClickHouse Cloud service's backups are its own
        ("", True, (2, 10), False),  # a replica still caches bytes
        ("", True, (0, 0), False),  # no replica answered the read
        ("", True, (2, 0), True),
    ],
)
async def test_the_step_holds_until_backups_and_caches_are_gone(
    world: _World, cloud: str, backups_done: bool, cached: tuple[int, int], done: bool
) -> None:
    world.warehouses["acme-wh"] = Warehouse(
        "acme-wh", OWN_WH.writer, OWN_WH.search, cloud_service=cloud
    )
    world.backups_left, world.cached = backups_done, cached
    record = _record("content_shards", content={"org_id": 7})
    assert await odc.shard_step(record) is done
    assert (("forget_backups", 9) in world.calls) is (cloud == "")
    assert (record.dropped_at is not None) is done
    assert any(c[0] == "forget_org" for c in world.calls) is done


async def test_a_cell_with_no_pooled_shard_keeps_no_dedicated_ids_and_drops_nothing(
    world: _World,
) -> None:
    world.shards = {9: OWN}
    world.places = {9: [12]}
    with pytest.raises(RuntimeError, match="no pooled content shard"):
        await odc.shard_step(_record("content_shards", content={"org_id": 7}))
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

    async def service_clients(warehouse: Warehouse) -> list[Client]:
        return [Client(warehouse.writer)]

    monkeypatch.setattr(org_deletions, "dropped_warehouses", dropped)
    monkeypatch.setattr(content_directory, "service_clients", service_clients)
    [(level, text)] = await odc.findings()
    assert level == content_backups.WARN
    assert "warehouse up of deleted org acme" in text and "ClickHouse Cloud service svc-1" in text
    assert expired.isoformat() in text

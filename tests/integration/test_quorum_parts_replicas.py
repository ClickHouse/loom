"""A delete that empties the last part a sequential quorum insert wrote, on two replicas:
`loom migrate` leaves the table keeping that empty part (`server.core.schema.quorum_parts`),
so sequentially consistent reads go on, on both replicas and after a merge takes the part
in. The same table with ClickHouse's default refuses them with code 289, which is why the
setting is there."""

from __future__ import annotations

import uuid
from collections.abc import Iterator
from typing import Any

import pytest

from server.cli import cell_move_copy
from server.core.ch import ExternalCHClient
from server.core.ch_errors import error_code
from server.core.ch_writes import sequential_quorum_insert_settings
from server.core.schema.quorum_parts import TABLES
from server.erasure.store import org_scope
from tests.integration._eventually import wait_until
from tests.integration._replica_shapes import ReplicaStack

pytestmark = [
    pytest.mark.replicated_ch,
    pytest.mark.lite_differs("reads two ClickHouse replicas; Lite is one node"),
]

_NOT_IN_QUORUM = 289
_NO_ROW_LEFT = "server default, no row left"
# The table's cleanup runs every second, so the default removes the empty part in the test,
# and no background merge takes that part in first: only the OPTIMIZE a case sends merges.
_SETTINGS = (
    "old_parts_lifetime = 1, cleanup_delay_period = 1, max_cleanup_delay_period = 1, "
    "cleanup_delay_period_random_add = 0, max_bytes_to_merge_at_max_space_in_pool = 1"
)


@pytest.fixture
def replicas(two_replica_shape: ReplicaStack) -> Iterator[tuple[Any, Any]]:
    clients = (two_replica_shape.client(0), two_replica_shape.client(1))
    try:
        yield clients
    finally:
        for client in clients:
            client.close()


@pytest.fixture
def emptied(
    two_replica_shape: ReplicaStack, replicas: tuple[Any, Any], request: pytest.FixtureRequest
) -> Iterator[str]:
    """A copy of `loom.code_repos` with the setting the migration gave it, or with the
    server's own when the case asks, whose last quorum part a delete emptied: every row of
    the table when the case says so."""
    first, _ = replicas
    table = f"{two_replica_shape.database}.quorum_parts_{uuid.uuid4().hex[:8]}"
    first.command(f"CREATE TABLE {table} AS {two_replica_shape.database}.code_repos")
    try:
        if request.param != "migrated":
            first.command(f"ALTER TABLE {table} RESET SETTING remove_empty_parts")
        first.command(f"ALTER TABLE {table} MODIFY SETTING {_SETTINGS}")
        for org in ("kept", "deleted"):
            first.insert(
                table,
                [(org, "ns")],
                column_names=["org", "namespace"],
                settings=sequential_quorum_insert_settings(),
            )
        gone = "1" if request.param == _NO_ROW_LEFT else "org = 'deleted'"
        first.command(f"ALTER TABLE {table} DELETE WHERE {gone}", settings={"mutations_sync": 2})
        yield table
    finally:
        first.command(f"DROP TABLE IF EXISTS {table} SYNC")


def _orgs(client: Any, table: str) -> list[str] | int:
    """The orgs a sequentially consistent read returns, or the code it fails with."""
    try:
        rows = client.query(
            f"SELECT org FROM {table} ORDER BY org",
            settings={"select_sequential_consistency": 1},
        ).result_rows
    except Exception as e:  # noqa: BLE001 — the code is the answer the case compares
        return error_code(e) or 0
    return [str(r[0]) for r in rows]


def _parts(client: Any, table: str) -> list[int]:
    """The rows of each part of `table` on this replica, the replaced ones included."""
    database, name = table.split(".")
    rows = client.query(
        "SELECT rows FROM system.parts WHERE database = {d:String} AND table = {t:String} "
        "ORDER BY rows",
        parameters={"d": database, "t": name},
    ).result_rows
    return [int(r[0]) for r in rows]


def _keep_empty_parts(stack: ReplicaStack) -> list[list[str]]:
    """The tables that keep their empty parts, on each replica."""
    sql = (
        "SELECT name FROM system.tables WHERE database = {db:String} "
        "AND engine_full LIKE '%remove_empty_parts = 0%' ORDER BY name"
    )
    return [[str(name) for (name,) in stack.query(i, sql, db=stack.database)] for i in (0, 1)]


def test_the_migrated_tables_keep_their_empty_parts_unless_partitioned_by_org(
    two_replica_shape: ReplicaStack,
) -> None:
    kept = sorted(set(TABLES) - {"namespaces"})
    assert _keep_empty_parts(two_replica_shape) == [kept, kept]


def test_under_the_postgres_authority_the_namespaces_keep_theirs_too(
    two_replica_shape_pg: ReplicaStack,
) -> None:
    """Its migrations make `loom.namespaces` without a partition key, and the mirror of the
    registry is a sequential quorum insert."""
    assert _keep_empty_parts(two_replica_shape_pg) == [sorted(TABLES), sorted(TABLES)]


@pytest.mark.parametrize("emptied", ["migrated"], indirect=True)
def test_reads_go_on_after_a_delete_empties_the_last_quorum_part(
    replicas: tuple[Any, Any], emptied: str
) -> None:
    first, _ = replicas
    # the cleanup that would remove an empty part has removed the part the delete replaced
    wait_until(
        lambda: [_parts(c, emptied) for c in replicas] == [[0, 1]] * 2,
        max_wait=60,
        interval=0.5,
        description="the replaced parts removed and the empty part left on both replicas",
    )
    assert [_orgs(c, emptied) for c in replicas] == [["kept"], ["kept"]]
    first.command(f"OPTIMIZE TABLE {emptied} FINAL", settings={"alter_sync": 2})
    assert [_orgs(c, emptied) for c in replicas] == [["kept"], ["kept"]]


# Every character a partition value could be read wrong by.
_DELETED = "o'b\\n{org}\u00fc\u754c"


@pytest.fixture
def registry(two_replica_shape: ReplicaStack, replicas: tuple[Any, Any]) -> Iterator[str]:
    """A copy of `loom.namespaces`, partitioned by org, with a sequential quorum insert of
    each org: the registry of a deployment that changed to the Postgres authority."""
    first, _ = replicas
    table = f"{two_replica_shape.database}.registry_{uuid.uuid4().hex[:8]}"
    first.command(f"CREATE TABLE {table} AS {two_replica_shape.database}.namespaces")
    try:
        first.command(f"ALTER TABLE {table} MODIFY SETTING {_SETTINGS}")
        for org in ("kept", _DELETED):
            first.insert(
                table,
                [(org, "ns", "owner@example.com")],
                column_names=["org", "namespace", "owner_email"],
                settings=sequential_quorum_insert_settings(),
            )
        yield table
    finally:
        first.command(f"DROP TABLE IF EXISTS {table} SYNC")


class _OnCopy(ExternalCHClient):
    """Loom's client, its statements on `loom.namespaces` sent to the copy `table`."""

    table = ""

    async def query_one(self, sql: str, params: Any = None, **kw: Any) -> Any:
        return await super().query_one(sql, {**params, "name": self.table.split(".")[1]}, **kw)

    async def execute(self, sql: str, params: Any = None, **kw: Any) -> int:
        return await super().execute(sql.replace(org_scope.NAMESPACES, self.table), params, **kw)


def _loom_client(kind: type[ExternalCHClient], stack: ReplicaStack) -> Any:
    return kind(
        host="127.0.0.1",
        port=stack.ports[0],
        secure=False,
        database=stack.database,
        username="loom",
        password="loomdev",
    )


def _left(replicas: tuple[Any, Any], table: str) -> None:
    wait_until(
        lambda: [_parts(c, table) for c in replicas] == [[1]] * 2,
        max_wait=60,
        interval=0.5,
        description="the dropped partition's part removed on both replicas",
    )
    assert [_orgs(c, table) for c in replicas] == [["kept"], ["kept"]]
    replicas[0].command(f"OPTIMIZE TABLE {table} FINAL", settings={"alter_sync": 2})
    assert [_orgs(c, table) for c in replicas] == [["kept"], ["kept"]]


async def test_an_orgs_deletion_drops_its_partition_of_a_registry_partitioned_by_org(
    two_replica_shape: ReplicaStack, replicas: tuple[Any, Any], registry: str
) -> None:
    """Fails when the deletion leaves Keeper naming a part the table no longer has, or when
    an org's name reaches ClickHouse as another partition's."""
    ch = _loom_client(_OnCopy, two_replica_shape)
    ch.table = registry
    await ch.connect()
    try:
        engine = "ReplicatedReplacingMergeTree"
        await org_scope.delete_orgs(org_scope.NAMESPACES, engine, [_DELETED], wait_s=60, ch=ch)
    finally:
        await ch.disconnect()
    _left(replicas, registry)


async def test_a_cell_moves_clear_drops_the_orgs_partition_of_such_a_registry(
    two_replica_shape: ReplicaStack, replicas: tuple[Any, Any], registry: str
) -> None:
    """Fails when the clear deletes the org's rows, whose part the next merge empties, or
    returns before both replicas dropped them."""
    ch = _loom_client(ExternalCHClient, two_replica_shape)
    await ch.connect()
    database, name = registry.split(".")
    try:
        table = await cell_move_copy.ch_target(ch, f"loom.{name}", {"loom": database})
        assert table is not None and table.by_org
        assert await cell_move_copy.clear_ch(ch, table, _DELETED)
        assert [c.query(f"SELECT DISTINCT org FROM {registry}").result_rows for c in replicas] == [
            [("kept",)]
        ] * 2
        assert not await cell_move_copy.clear_ch(ch, table, _DELETED)
    finally:
        await ch.disconnect()
    _left(replicas, registry)


# The repairs of docs/operations/troubleshooting.md for a partition with rows and without.
_INSERT = (
    "INSERT INTO {t} SELECT * FROM {t} WHERE _partition_id = 'all' LIMIT 1 "
    "SETTINGS insert_quorum = 'auto', insert_quorum_parallel = 0, async_insert = 0, "
    "insert_deduplicate = 0"
)
_DROP = "ALTER TABLE {t} DROP PARTITION ID 'all'"


@pytest.mark.parametrize(
    ("emptied", "repair", "left"),
    [("server default", _INSERT, ["kept", "kept"]), (_NO_ROW_LEFT, _DROP, [])],
    indirect=["emptied"],
    ids=["a row left", "no row left"],
)
def test_the_servers_default_refuses_the_reads_until_the_repair(
    replicas: tuple[Any, Any], emptied: str, repair: str, left: list[str]
) -> None:
    first, _ = replicas
    wait_until(
        lambda: [_orgs(c, emptied) for c in replicas] == [_NOT_IN_QUORUM] * 2,
        max_wait=60,
        interval=0.5,
        description="the empty part removed on both replicas",
    )
    first.command(repair.format(t=emptied), settings={"alter_sync": 2})
    assert [_orgs(c, emptied) for c in replicas] == [left, left]

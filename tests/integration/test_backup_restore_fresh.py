"""`loom backup run` and `loom backup restore` of every table group, content included, on a
database pair of the test's own (`_backup_database.own_database`), lost and restored under
the same names.

The governance and memory backups are incremental on the full ones taken before them, and
the restore takes them with the content full: every backed-up table then holds what it held
at the backup's point, a row written after it is absent, no restored `running` row is left
open, every refreshable view runs again, and a second restore into the database refuses.
The targets of the refreshable views are not compared: a view the restore starts again
appends its watermark row.

An erasure's mutation held in flight (merges stopped on `loom.memory`) holds no backup
back: the path names its creation, where the restore says the replay starts. A patch left
in a partition the mutation has still to do fails the run at once and names it, since the
patch's fold would run only after the mutation.

The retention pass of a running deployment puts a TTL on tables no migration gives one,
`loom.read_receipts` among them: each such table takes the TTL it carried in the backup
before its rows are restored, and a table the source kept without the block-number columns
is exchanged for the copy of its definition there. Any other difference between a table's
definition in the backup and the one the restore's migrate created refuses the restore: a
vector index re-declared at another width than LOOM_EMBEDDING_DIM's names the table and
that setting."""

from __future__ import annotations

import asyncio
import re
import time
from typing import Any

import pytest

from server.cli import backup
from server.core import backup_points, governance_journal
from server.core.backup_groups import GROUPS, parse_path, tables_of
from server.core.ch_names import database
from server.core.datetimes import iso_utc_ms
from server.core.retention_stamps import read_time
from server.core.schema import vector_index_ddl
from server.settings import settings
from server.storage import retention_overrides, retention_state
from tests.integration._backup_database import OwnDatabase, own_database  # noqa: F401 — a fixture

pytestmark = [pytest.mark.recovery]

ORG = "acme"
_TARGET = re.compile(r"\bTO\s+`?\w+`?\.`?(\w+)`?")


async def _namespace(ch: Any, name: str) -> None:
    with governance_journal.ungoverned("a governance row the backups carry, of the test's own"):
        await ch.execute(
            "INSERT INTO loom.namespaces (org, namespace, owner_email) VALUES"
            " ({org:String}, {ns:String}, 'owner@example.com')",
            params={"org": ORG, "ns": name},
            settings={"async_insert": 0},
        )


async def _memory(ch: Any, key: str) -> None:
    await ch.execute(
        "INSERT INTO loom.memory (org, namespace, agent, user_id, session_id, memory_key,"
        " memory_type, value) VALUES ({org:String}, 'eng', 'agent-1', '-', '-', {key:String},"
        " 'fact', 'a value')",
        params={"org": ORG, "key": key},
        settings={"async_insert": 0},
    )


async def _document(ch: Any, uri: str) -> None:
    await ch.execute(
        "INSERT INTO loom.documents (org, namespace, source_uri, content, version) VALUES"
        " ({org:String}, 'eng', {uri:String}, 'a document', 1)",
        params={"org": ORG, "uri": uri},
        settings={"async_insert": 0},
    )


async def _memory_keys(ch: Any) -> list[str]:
    rows = await ch.query_all(
        "SELECT memory_key FROM loom.memory FINAL WHERE org = {org:String} ORDER BY memory_key",
        params={"org": ORG},
    )
    return [str(r["memory_key"]) for r in rows]


async def _views(ch: Any) -> list[str]:
    rows = await ch.query_all(
        "SELECT DISTINCT view FROM system.view_refreshes WHERE database = {db:String}",
        params={"db": database()},
    )
    return sorted(str(r["view"]) for r in rows)


async def _view_targets(ch: Any, views: list[str]) -> set[str]:
    rows = await ch.query_all(
        "SELECT create_table_query AS q FROM system.tables"
        " WHERE database = {db:String} AND name IN {views:Array(String)}",
        params={"db": database(), "views": views},
    )
    return {f"loom.{m[1]}" for r in rows if (m := _TARGET.search(str(r["q"])))}


async def _readings(ch: Any, groups: tuple[str, ...], *, leave_out: set[str]) -> dict[str, int]:
    """The row count of each table of `groups`, every engine that merges rows read with
    FINAL, so a merge of the restored parts changes no reading."""
    rows = await ch.query_all(
        "SELECT name, engine FROM system.tables WHERE database = {db:String}"
        " AND engine LIKE '%MergeTree%' AND NOT startsWith(name, '.inner')",
        params={"db": database()},
    )
    existing = [f"loom.{r['name']}" for r in rows]
    counts = {}
    for group in groups:
        for table in tables_of(group, existing):  # type: ignore[arg-type]
            if table not in leave_out:
                (row,) = await ch.query_all(
                    f"SELECT count() AS n FROM {table}", settings={"final": 1}
                )
                counts[table] = int(row["n"])
    return counts


@pytest.mark.asyncio
async def test_every_group_restores_from_an_incremental_chain_into_a_fresh_database(
    own_database: OwnDatabase,  # noqa: F811 — the fixture
) -> None:
    own, ch = own_database, own_database.ch
    # No refreshable view moves a table between a reading and the backup after it.
    views = await _views(ch)
    assert views
    for view in views:
        await ch.execute(f"SYSTEM STOP VIEW loom.{view}")
    # This process flushes the write marks earlier tests left in its buffer on a timer.
    leave_out = await _view_targets(ch, views) | {
        "loom.backup_points",
        "loom.namespace_write_marks",
    }
    await _namespace(ch, "eng")
    await _memory(ch, "k1")
    await _document(ch, "doc://0")
    # Each group's tables are read just before the backup the restore takes of them: a
    # memory write after the content backup reaches content tables through its views.
    before = await _readings(ch, ("content",), leave_out=leave_out)
    full = await asyncio.to_thread(own.backup_run, "governance", "memory", "content")
    await _namespace(ch, "ops")
    await _memory(ch, "k2")
    before |= await _readings(ch, ("governance", "memory"), leave_out=leave_out)
    later = await asyncio.to_thread(own.backup_run, "governance", "memory")
    for group in ("governance", "memory"):
        done = {a.detail["path"]: a for a in await backup_points.attempts(group, "completed")}
        assert done[later[group]].base_point == done[full[group]].point
    await _memory(ch, "k3")

    paths = {"governance": later["governance"], "memory": later["memory"]}
    paths["content"] = full["content"]
    await asyncio.to_thread(own.lose)
    restored = await asyncio.to_thread(own.restore, paths)
    assert "restored; run the step above" in restored.stdout
    assert await _readings(ch, GROUPS, leave_out=leave_out) == before
    assert await _memory_keys(ch) == ["k1", "k2"]
    # The governance backup brought back its own `running` row, which the restore ended.
    assert await backup_points.open_running() == []
    assert [g for g in GROUPS if await backup_points.backup_running(g)] == []
    rows = await ch.query_all(
        "SELECT view, status FROM system.view_refreshes WHERE database = {db:String}",
        params={"db": database()},
    )
    assert sorted(str(r["view"]) for r in rows) == views
    assert all(r["status"] != "Disabled" for r in rows), rows

    again = await asyncio.to_thread(
        own.loom,
        "backup",
        "restore",
        *(arg for group, path in paths.items() for arg in ("--from", f"{group}={path}")),
        "--apply",
    )
    assert again.returncode == 2, again.stdout + again.stderr
    assert "a restore goes into a fresh database" in again.stderr


@pytest.mark.asyncio
async def test_a_mutation_in_flight_starts_the_replay_and_a_fold_behind_it_fails_at_once(
    own_database: OwnDatabase,  # noqa: F811 — the fixture
) -> None:
    own, ch = own_database, own_database.ch
    if "loom.memory" not in await retention_state.lightweight_tables(ch):
        pytest.skip("loom.memory takes no lightweight update here: no patch part to fold")
    await _memory(ch, "k1")
    await _memory(ch, "k2")
    await ch.execute("SYSTEM STOP MERGES loom.memory")
    try:
        await ch.execute(
            "ALTER TABLE loom.memory DELETE WHERE org = {org:String} AND memory_key = 'k2'",
            params={"org": ORG},
            settings={"mutations_sync": 0},
        )
        (mutation,) = await ch.query_all(
            "SELECT mutation_id, create_time FROM system.mutations"
            " WHERE database = {db:String} AND table = 'memory' AND NOT is_done",
            params={"db": database()},
        )
        created = read_time(mutation["create_time"])
        paths = await asyncio.to_thread(own.backup_run, "memory")
        assert parse_path(paths["memory"]).in_flight_since == created

        # A patch in a partition the mutation has still to do: its fold would wait.
        await ch.execute(
            "UPDATE loom.memory SET value = 'patched'"
            " WHERE org = {org:String} AND memory_key = 'k1'",
            params={"org": ORG},
        )
        started = time.monotonic()
        failed = await asyncio.to_thread(own.loom, "backup", "run", "--group", "memory")
        assert failed.returncode == 1, failed.stdout + failed.stderr
        assert f"waits behind mutation {mutation['mutation_id']}" in failed.stderr
        assert time.monotonic() - started < backup.WAIT_S
    finally:
        await ch.execute("SYSTEM START MERGES loom.memory")

    await asyncio.to_thread(own.lose)
    restored = await asyncio.to_thread(own.restore, paths)
    assert (
        f"memory: mutations were in flight from {iso_utc_ms(created)}; its point is that time"
    ) in restored.stdout
    # The backup holds the row the mutation deletes: the replay from its start removes it.
    assert await _memory_keys(ch) == ["k1", "k2"]


@pytest.mark.asyncio
async def test_a_table_the_retention_pass_put_a_ttl_on_restores_with_that_ttl(
    own_database: OwnDatabase,  # noqa: F811 — the fixture
) -> None:
    own, ch = own_database, own_database.ch
    await retention_overrides.apply(settings, ch=ch, leader=True)
    ttl = await retention_overrides.current_ttl(ch, "loom.read_receipts")
    assert ttl, "retention_read_receipts_days puts a TTL on loom.read_receipts"
    await _memory(ch, "k1")

    await asyncio.to_thread(own.fold_probe_backup_restore, "memory")
    assert await _memory_keys(ch) == ["k1"]
    assert await retention_overrides.current_ttl(ch, "loom.read_receipts") == ttl
    # The copies the TTLs were read from are dropped.
    copies = await ch.query_all(
        "SELECT name FROM system.tables WHERE database = {db:String}"
        " AND startsWith(name, '_restore_')",
        params={"db": database()},
    )
    assert copies == []


@pytest.mark.asyncio
async def test_a_vector_index_of_another_width_refuses_the_restore_and_names_the_setting(
    own_database: OwnDatabase,  # noqa: F811 — the fixture
) -> None:
    """A model chosen in the dashboard re-declares the vector index at its own width, while
    the restore's migrate sizes it from LOOM_EMBEDDING_DIM: the restore refuses the table
    rather than restore parts its index cannot hold."""
    own, ch = own_database, own_database.ch
    width = 2 * int(settings.embedding_dim)
    for statement in vector_index_ddl.redeclare_statements("memory_vectors", width):
        await ch.execute(statement)
    paths = await asyncio.to_thread(own.backup_run, "content")
    await asyncio.to_thread(own.lose)

    refused = await asyncio.to_thread(
        own.loom, "backup", "restore", "--from", f"content={paths['content']}", "--apply"
    )
    assert refused.returncode == 1, refused.stdout + refused.stderr
    assert "different definition" in refused.stderr
    assert ".memory_vectors in the backup differs" in refused.stderr
    assert "LOOM_EMBEDDING_DIM (the width of the vector tables)" in refused.stderr

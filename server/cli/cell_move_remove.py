"""`loom cell move backed-up` and `remove`: the end of an org's move, once it flipped
(docs/architecture/cells.md, "Removal"). The source cell (C1) keeps its copy of the org
after the flip, sealed under its `moved` row, until the target (C2) has a backup that
holds the copy: `backed-up` records C2's backups, each started an hour or more after the
flip, and `remove` then empties C1 of the org and ends the move.

`remove`:

1. takes the move over as a removal and writes its owner on C1's `moved` row and C2's
   `held` row, so the fence admits its sessions at C1 and a restore of C2, which seals C2's
   row, stops it;
2. writes C1's `org.move_out` audit row, which names the move, C2 and the flip's time T,
   and digests the org's audit rows at C1 dated before T, day by day;
3. records its start at the router: from here C1's copy is no longer whole;
4. deletes the org's rows at C1 from every table removal empties
   (`cell_move_inventory.removed`, refresh targets included), Postgres in batches,
   `namespaces` after ClickHouse, each batch and ClickHouse statement after a read of C2's
   row; then the org's move records and its registry row at C1;
5. proves C1 empty: every removed table, and every table whose rows refuse a move, holds
   no row of the org on any replica, and no table the inventory does not name holds one;
6. deletes the org's Postgres erasure ledger rows at C1, last;
7. drops C1's constraints of the move, clears C1's `move_id`, ends the move `done` at the
   router, then clears C2's `source_residue` and `move_id` and the move's unit records
   there. C2's row names the move until the router has ended it, so a restore of C2 that
   brings back a `held` row with no move while the move is unfinished brings back one from
   before the move.

C1 keeps its `moved` row, its audit trail and governance outbox, ClickHouse's erasure
ledgers and its usage meter rows to their own expiry. Every step is one a re-run repeats or
finds done: a re-run that finds C1's `move_id` cleared goes on at the router, and one that
finds the move `done` clears C2's row.
"""

from __future__ import annotations

import hashlib
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from server.cli import cell_move as move
from server.cli import cell_move_copy as copy
from server.cli import cell_move_fence as fence
from server.cli import cell_move_inventory as inventory
from server.core import ch_names, org_move
from server.core.sql_literal import sql_string
from server.settings import settings

MOVE_OUT = "org.move_out"
# Rows one Postgres delete batch takes.
BATCH = 5000  # not a setting: bounds one transaction's locks
# Deleted after the other Postgres tables and the ClickHouse statements: while they remain,
# the cell's SQL surface still leaves out the org's restricted namespaces.
_LAST = ("code_repos", "namespaces")
# The tables of a cell that record a move's work, by move id.
MOVE_TABLES = ("cell_move_units", "cell_move_dirty", "cell_move_claimed", "cell_move_objects")
# A cell's row of the org as removal and a restore read it.
ROW = "SELECT state, move_id, owner, peer_cell, source_residue FROM loom.tenancy WHERE org = $1"

Refused, Blocked = move.Refused, move.Blocked
Guard = Callable[[], Awaitable[None]]


@dataclass(frozen=True)
class Store:
    """One cell's stores as removal empties them: its Postgres, its ClickHouse, the
    physical databases of the ClickHouse aliases, and its cluster ('' on one server)."""

    pg: Any
    ch: Any
    databases: dict[str, str]
    cluster: str = ""

    def every_replica(self, physical: str) -> str:
        """`physical` read on every replica of the cell."""
        if not self.cluster:
            return physical
        db, table = physical.split(".", 1)
        return f"clusterAllReplicas({sql_string(self.cluster)}, {db}, {table})"

    @property
    def read_settings(self) -> dict[str, Any]:
        return {"skip_unavailable_shards": 0} if self.cluster else {}

    def physical(self, name: str) -> str:
        alias, table = name.split(".", 1)
        return f"{ch_names.quote(self.databases[alias])}.{ch_names.quote(table)}"

    async def one(self, sql: str, params: dict[str, Any], *, every: bool) -> dict[str, Any]:
        """The one row of `sql`, read with every replica's settings when `every` is set."""
        rows = await self.ch.query_all(sql, params, settings=self.read_settings if every else None)
        return dict(rows[0])


def source_store(cells: move.Cells) -> Store:
    return Store(
        cells.source_pg,
        cells.source_ch,
        cells.databases()[0],
        str(cells.source.ch_cluster or ""),
    )


# --- `backed-up` --------------------------------------------------------------------------


async def backed_up(
    directory: move.Directory,
    org: str,
    postgres_start: datetime,
    postgres_backup: str,
    clickhouse_start: datetime,
) -> dict[str, Any]:
    """Record C2's backups on X's flipped move into this cell."""
    found = await directory.unfinished(org)
    if found is None or found["to_cell"] != settings.cell:
        raise Refused(f"org {org!r} has no unfinished move into this cell")
    recorded = await directory.call(
        "POST",
        f"/{found['move_id']}/backed-up",
        {
            "postgres_start": postgres_start.isoformat(),
            "postgres_backup": postgres_backup,
            "clickhouse_start": clickhouse_start.isoformat(),
        },
    )
    return {"org": org, "move_id": recorded["move_id"], "backups": recorded["backups"]}


# --- Deletes ------------------------------------------------------------------------------


async def _pg_exists(conn: Any, name: str) -> bool:
    return bool(await conn.fetchval("SELECT to_regclass($1) IS NOT NULL", f"loom.{name}"))


async def _pg_holds(conn: Any, name: str, org: str) -> bool:
    return bool(
        await conn.fetchval(f"SELECT EXISTS (SELECT 1 FROM loom.{name} WHERE org = $1)", org)
    )


async def _ch_table(store: Store, name: str) -> copy.ChTable | None:
    """`name` as the cell stores it, or None where the cell has no such table."""
    try:
        return await copy.ch_table(
            store.ch, store.ch, name, (store.databases, store.databases), staged=False
        )
    except copy.NotCopyable:
        return None


async def _ch_count(store: Store, physical: str, org: str, *, every: bool) -> int:
    source = store.every_replica(physical) if every else physical
    row = await store.one(
        f"SELECT count() AS n FROM (SELECT 1 FROM {source} WHERE org = {{org:String}} LIMIT 1)",
        {"org": org},
        every=every,
    )
    return int(row["n"])


async def empty(store: Store, the: copy.Move, guard: Guard) -> dict[str, Any]:
    """Delete the org's rows at `store` from every table removal empties, on the move's
    own session (`the`'s id and owner, which the cell's row of the org must name), each
    batch and ClickHouse statement after `guard()`. Returns the Postgres tables it deleted
    from with their row counts, and the ClickHouse tables, whose deletes count nothing."""
    org = the.org
    pg_rows: dict[str, int] = {}
    ch_tables: list[str] = []
    pg_tables = inventory.removed(inventory.POSTGRES)
    first = [n for n in pg_tables if n not in _LAST]
    last = [n for n in pg_tables if n in _LAST]

    async def _pg(name: str) -> None:
        if await _pg_exists(store.pg, name) and await _pg_holds(store.pg, name, org):
            pg_rows[f"loom.{name}"] = await copy.clear_pg(
                store.pg, the, name, batch=BATCH, before=guard
            )

    for name in first:
        await _pg(name)
    for name in inventory.removed(inventory.CLICKHOUSE):
        table = await _ch_table(store, name)
        if table is None or not await _ch_count(store, table.target, org, every=False):
            continue
        await guard()
        await copy.clear_ch(store.ch, table, org)
        ch_tables.append(name)
    for name in last:
        await _pg(name)
    await _move_records(store, the)
    return {"postgres_rows": pg_rows, "clickhouse_tables": ch_tables}


async def _move_records(store: Store, the: copy.Move) -> None:
    """The org's move records at the cell and its registry row, which the writer
    contract of `loom.orgs` takes."""
    from server.core import org_registry

    async with store.pg.transaction():
        await copy.as_move(store.pg, the)
        await store.pg.execute("DELETE FROM loom.cell_move_units WHERE org = $1", the.org)
        for table in MOVE_TABLES:
            await store.pg.execute(f"DELETE FROM loom.{table} WHERE move_id = $1", the.move_id)
        await store.pg.execute("SELECT pg_advisory_xact_lock($1)", org_registry.ORGS_SEQ_LOCK)
        await store.pg.execute("DELETE FROM loom.orgs WHERE org = $1", the.org)


async def residue(store: Store, org: str) -> list[str]:
    """Each table at `store` that still holds a row of the org on some replica: a table
    removal empties, a table whose rows would have refused the move, or one the inventory
    does not name. The ClickHouse tables are read on every replica; one that does not
    answer fails the read."""
    left: list[str] = []
    for name in inventory.removed(inventory.POSTGRES):
        if await _pg_exists(store.pg, name) and await _pg_holds(store.pg, name, org):
            left.append(f"postgres loom.{name}")
    for name in inventory.refused(inventory.POSTGRES):
        if await _pg_exists(store.pg, name) and await _pg_holds(store.pg, name, org):
            left.append(f"postgres loom.{name} (refused at plan)")
    for name in inventory.removed(inventory.CLICKHOUSE):
        table = await _ch_table(store, name)
        if table is not None and await _ch_count(store, table.target, org, every=True):
            left.append(f"clickhouse {name}")
    for name in inventory.refused(inventory.CLICKHOUSE):
        table = await _ch_table(store, name)
        if table is not None and await _ch_count(store, table.target, org, every=True):
            left.append(f"clickhouse {name} (refused at plan)")
    for name in await _unnamed_pg(store):
        if await _pg_holds(store.pg, name, org):
            left.append(f"postgres loom.{name} (a table the move's inventory does not name)")
    for physical in await _unnamed_ch(store):
        if await _ch_count(store, physical, org, every=True):
            left.append(f"clickhouse {physical} (a table the move's inventory does not name)")
    return left


async def _unnamed_pg(store: Store) -> list[str]:
    rows = await store.pg.fetch(
        "SELECT c.relname FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace "
        "JOIN pg_attribute a ON a.attrelid = c.oid WHERE n.nspname = 'loom' "
        "AND c.relkind IN ('r', 'p') AND NOT c.relispartition AND a.attname = 'org' "
        "AND NOT a.attisdropped ORDER BY c.relname"
    )
    return [str(r["relname"]) for r in rows if str(r["relname"]) not in inventory.POSTGRES]


async def _unnamed_ch(store: Store) -> list[str]:
    logical = {physical: alias for alias, physical in store.databases.items()}
    rows = await store.ch.query_all(
        "SELECT c.database AS db, c.table AS t FROM system.columns c "
        "JOIN system.tables t ON t.database = c.database AND t.name = c.table "
        "WHERE c.database IN {dbs:Array(String)} AND c.name = 'org' "
        "AND t.engine NOT LIKE '%View' AND NOT startsWith(c.table, '.inner') "
        "ORDER BY c.database, c.table",
        {"dbs": sorted(logical)},
    )
    return [
        f"{ch_names.quote(str(r['db']))}.{ch_names.quote(str(r['t']))}"
        for r in rows
        if f"{logical[str(r['db'])]}.{r['t']}" not in inventory.CLICKHOUSE
    ]


async def delete_ledger(store: Store, the: copy.Move, guard: Guard) -> int:
    """The org's Postgres erasure ledger rows at the cell, in batches, last: once they are
    gone nothing at the cell records what its erasures of the org did."""
    if not await _pg_exists(store.pg, inventory.LEDGER):
        return 0
    return await copy.clear_pg(store.pg, the, inventory.LEDGER, batch=BATCH, before=guard)


# --- The audit anchor ---------------------------------------------------------------------


def _day_start(day: str) -> datetime:
    return datetime.fromisoformat(day).replace(tzinfo=UTC)


def anchor_digest(days: list[dict[str, Any]]) -> str:
    """SHA-256 over each day's date, distinct row count and row digest, in day order."""
    lines = "".join(f"{d['day']} {d['rows']} {d['digest']}\n" for d in days)
    return hashlib.sha256(lines.encode("ascii")).hexdigest()


async def audit_days(store: Store, org: str, t: datetime) -> list[dict[str, Any]]:
    """For each UTC day holding a row of the org at the cell dated before `t`: its date,
    the count of its distinct row hashes and their order-independent digest, read on every
    replica, one day at a time so a read holds one day's hashes."""
    from server.insights.domain.audit_checkpoints import rows_digest_sql

    log = store.every_replica(store.physical("loom.audit_log"))
    bound = "toDateTime64({t:String}, 3, 'UTC')"
    rows = await store.ch.query_all(
        f"SELECT DISTINCT toString(toDate(ts)) AS day FROM {log} "
        f"WHERE org = {{org:String}} AND ts < {bound} ORDER BY day",
        {"org": org, "t": _ms(t)},
        settings=store.read_settings,
    )
    days: list[dict[str, Any]] = []
    for r in rows:
        start = _day_start(str(r["day"]))
        end = min(start + timedelta(days=1), t)
        found = await store.one(
            "SELECT uniqExact(row_hash) AS n, "
            f"{rows_digest_sql('row_hash', 'groupUniqArray')} AS digest "
            f"FROM {log} WHERE org = {{org:String}} AND ts >= toDateTime64({{s:String}}, 3, "
            "'UTC') AND ts < toDateTime64({e:String}, 3, 'UTC')",
            {"org": org, "s": _ms(start), "e": _ms(end)},
            every=True,
        )
        days.append({"day": str(r["day"]), "rows": int(found["n"]), "digest": str(found["digest"])})
    return days


def _ms(value: datetime) -> str:
    """A time as ClickHouse reads it, to the millisecond, the precision of `audit_log.ts`."""
    return value.astimezone(UTC).strftime("%Y-%m-%d %H:%M:%S.%f")[:-3]


async def write_move_out(store: Store, the: copy.Move, to_cell: str, t: datetime) -> bool:
    """C1's `org.move_out` row, written once: the move, C2, T and the org's audit days
    before T with their digest. False when C1 holds it already. The backups removal waits
    for started an hour after T, past the audit checkpoints' grace, so every row of the org
    dated before T has landed by now."""
    from server.core.ch_writes import committed_insert_settings
    from server.observability import audit

    log = store.every_replica(store.physical("loom.audit_log"))
    found = await store.one(
        f"SELECT count() AS n FROM {log} WHERE org = {{org:String}} "
        "AND event_type = {e:String} AND request_id = {m:String}",
        {"org": the.org, "e": MOVE_OUT, "m": the.move_id},
        every=True,
    )
    if int(found["n"]):
        return False
    t = t.replace(microsecond=t.microsecond // 1000 * 1000)
    days = await audit_days(store, the.org, t)
    row = audit.audit_row(
        MOVE_OUT,
        the.org,
        "-",
        f"cli:cell move {the.move_id}",
        {
            "move_id": the.move_id,
            "to_cell": to_cell,
            "t": t.isoformat(),
            "days": days,
            "digest": anchor_digest(days),
        },
        request_id=the.move_id,
    )
    await _insert_row(store, "loom.audit_log", row, committed_insert_settings())
    return True


async def _insert_row(store: Store, name: str, row: dict[str, Any], insert_settings: Any) -> None:
    """One row into the cell's own `name`, each value bound with the type the cell's table
    gives its column: a source cell's tables have names of their own, which the client's
    insert path does not resolve."""
    alias, table = name.split(".", 1)
    found = await store.ch.query_all(
        "SELECT name, type FROM system.columns WHERE database = {d:String} AND table = {t:String}",
        {"d": store.databases[alias], "t": table},
    )
    types = {str(r["name"]): str(r["type"]) for r in found}
    columns = [c for c in row if c in types]
    names = ", ".join(ch_names.quote(c) for c in columns)
    values = ", ".join(f"{{v{i}:{types[c]}}}" for i, c in enumerate(columns))
    await store.ch.execute(
        f"INSERT INTO {store.physical(name)} ({names}) SELECT {values}",
        {f"v{i}": row[c] for i, c in enumerate(columns)},
        settings=insert_settings,
    )


# --- `remove` -----------------------------------------------------------------------------


def _owners(found: dict[str, Any]) -> list[str]:
    """The owners a removal takes the rows from: a run's, a removal's and a `recover`'s."""
    kinds = ("run", "remove", "recover")
    return sorted(o for o, held in found["owners"].items() if held.get("kind") in kinds)


async def _own(cells: move.Cells, the: copy.Move, found: dict[str, Any]) -> bool:
    """Write the removal's owner on both rows; True when C1's part is done already (its row
    `moved` with no move), which a crashed removal leaves."""
    c1 = await cells.source_pg.fetchrow(ROW, the.org)
    if c1 is None or c1["state"] != "moved" or c1["peer_cell"] != settings.cell:
        raise Refused(f"the source cell's row of {the.org!r} is not `moved` to this cell")
    source_done = c1["move_id"] is None
    if not source_done:
        status = await move.write_tenancy(
            cells.source_pg,
            "UPDATE loom.tenancy SET owner = $3, change_seq = $1 WHERE org = $2 "
            "AND state = 'moved' AND move_id = $4 AND owner = ANY($5::text[])",
            the.org,
            the.owner,
            the.move_id,
            _owners(found),
        )
        if status != "UPDATE 1":
            raise Refused(f"the source cell's row of {the.org!r} names another move or owner")
    status = await move.write_tenancy(
        cells.target_pg,
        "UPDATE loom.tenancy SET owner = $3, change_seq = $1 WHERE org = $2 "
        "AND state = 'held' AND move_id = $4",
        the.org,
        the.owner,
        the.move_id,
    )
    if status != "UPDATE 1":
        raise Blocked(_stopped(the.org))
    return source_done


def _stopped(org: str) -> str:
    return (
        f"this cell's row of {org!r} is not `held` under this removal: a restore of this "
        f"cell stopped the move; run `loom cell move recover --org {org}`"
    )


def target_guard(cells: move.Cells, the: copy.Move) -> Guard:
    """A read of C2's row before each batch: `held`, naming the move, under the removal's
    owner. Any other row, or none read, stops removal (exit 5): a restore of C2 seals the
    row, and a batch already sent deletes only what the backup removal rests on holds."""

    async def guard() -> None:
        try:
            row = await cells.target_pg.fetchrow(ROW, the.org)
        except Exception as e:  # noqa: BLE001 — an unread target stops removal, named
            raise Blocked(f"this cell's row of {the.org!r} could not be read: {e}") from None
        if row is None or (row["state"], row["move_id"], row["owner"]) != (
            org_move.HELD,
            the.move_id,
            the.owner,
        ):
            raise Blocked(_stopped(the.org))

    return guard


async def remove(cells: move.Cells, directory: move.Directory, org: str) -> dict[str, Any]:
    found = await directory.unfinished(org)
    if found is None:
        last = await directory.latest(org)
        if last is not None and last["state"] == "done" and last["to_cell"] == settings.cell:
            await _end_at_target(cells, copy.Move(last["move_id"], last["owner"], org))
            return {"org": org, "move_id": last["move_id"], "state": "done"}
        raise Refused(f"org {org!r} has no flipped move into this cell")
    if (found["from_cell"], found["to_cell"]) != (cells.source.cell, settings.cell):
        raise Refused(f"move {found['move_id']} of {org!r} is not from the source to here")
    if found["state"] != "flipped":
        raise Refused(f"move {found['move_id']} is {found['state']}: `apply` flips it first")
    if found["backups"] is None:
        raise Refused(
            f"move {found['move_id']} records no backup of this cell: once a backup of each "
            "store that started an hour or more after the flip has finished, run "
            "`loom cell move backed-up`"
        )
    await move.check_readers(cells)
    owner = move.new_owner("remove")
    taken = await move.claim(cells, directory, found, owner)
    the = copy.Move(taken["move_id"], owner["owner"], org)
    source = source_store(cells)
    guard = target_guard(cells, the)
    result: dict[str, Any] = {"org": org, "move_id": the.move_id, "owner": the.owner}
    if not await _own(cells, the, taken):
        t = datetime.fromisoformat(taken["flipped_at"])
        result["anchor_written"] = await write_move_out(source, the, settings.cell, t)
        await directory.call("POST", f"/{the.move_id}/removing", {"owner": the.owner})
        result["deleted"] = await empty(source, the, guard)
        if left := await residue(source, org):
            raise Blocked(f"the source still holds rows of {org!r}: {'; '.join(left)}")
        result["ledger_rows"] = await delete_ledger(source, the, guard)
        side = await fence.side(cells.source_ch, source.cluster)
        await fence.drop(side, source.databases.values(), the.move_id, fence.DROP_S)
        status = await move.write_tenancy(
            cells.source_pg,
            "UPDATE loom.tenancy SET move_id = NULL, owner = NULL, change_seq = $1, "
            "state_at = now() WHERE org = $2 AND state = 'moved' AND move_id = $3 "
            "AND owner = $4",
            org,
            the.move_id,
            the.owner,
        )
        if status != "UPDATE 1":
            raise Blocked(f"the source cell's row of {org!r} changed under this removal")
    done = await directory.call("POST", f"/{the.move_id}/done", {"owner": the.owner})
    await _end_at_target(cells, the)
    return {**result, "state": done["state"]}


async def _end_at_target(cells: move.Cells, the: copy.Move) -> None:
    """Once the router has ended the move: C2's row as a finished move leaves it (`held`,
    no move, no residue at the source) and the move's unit and object records there, in
    one transaction. A row already cleared passes."""
    from server.core import org_registry

    conn = cells.target_pg
    async with conn.transaction():
        await conn.execute("SELECT pg_advisory_xact_lock($1)", org_registry.ORGS_SEQ_LOCK)
        seq = await conn.fetchval("SELECT nextval('loom.orgs_change_seq')")
        status = await conn.execute(
            "UPDATE loom.tenancy SET move_id = NULL, owner = NULL, source_residue = false, "
            "change_seq = $1, state_at = now() WHERE org = $2 AND state = 'held' "
            "AND move_id = $3 AND owner = $4",
            seq,
            the.org,
            the.move_id,
            the.owner,
        )
        if status == "UPDATE 0":
            row = await conn.fetchrow(ROW, the.org)
            if row is None or (row["state"], row["move_id"]) != (org_move.HELD, None):
                raise Blocked(
                    f"this cell's row of {the.org!r} is not `held` under the ended move "
                    f"{the.move_id}: read `loom cell move status`"
                )
        await conn.execute(
            "DELETE FROM loom.cell_move_units WHERE org = $1 AND move_id = $2",
            the.org,
            the.move_id,
        )
        await conn.execute("DELETE FROM loom.cell_move_objects WHERE move_id = $1", the.move_id)

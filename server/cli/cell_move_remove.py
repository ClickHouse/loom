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
   and digests the org's audit rows at C1 dated before T, one audit checkpoint window at a
   time, folded by day;
3. records its start at the router: from here C1's copy is no longer whole;
4. leaves an id-only `dropped` `placement` row on each of C1's pooled content shards for
   each namespace of the org with no row there, detaches the org's dedicated shards from C1
   and deletes C1's backups of them (`cell_move_content.leave`); then deletes the org's
   rows at C1 from every table removal empties (`cell_move_inventory.removed`, refresh
   targets included), Postgres in batches, `namespaces` after ClickHouse, each batch and
   ClickHouse delete after a read of C2's row, and each batch of `code_repos` marking the
   org in `code_repos_changes`, and its decision move stamps from both stores' control
   state (`delete_stamps`); then the org's move records and its registry row at C1;
5. proves C1 empty: every removed table, and every table whose rows refuse a move, holds
   no row of the org on any replica, and no table the inventory does not name holds one;
6. deletes the org's Postgres erasure ledger rows at C1, last;
7. drops C1's constraints of the move, clears C1's `move_id`, drops the move's fence on
   both cells, ends the move `done` at the router, then clears C2's `source_residue` and
   `move_id` and the move's unit records there. C2's row names the move until the router
   has ended it, so a restore of C2 that brings back a `held` row with no move while the
   move is unfinished brings back one from before the move.

C1 keeps its `moved` row, the org's `code_repos_changes` row, its audit trail and
governance outbox, ClickHouse's erasure ledgers and its usage meter rows to their own
expiry. Every step is one a re-run repeats or finds done: a re-run that finds C1's
`move_id` cleared goes on at the router, and one that finds the move `done` clears C2's
row.
"""

from __future__ import annotations

import hashlib
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from server.cli import cell_move as move
from server.cli import cell_move_content, cell_move_copy
from server.cli import cell_move_fence as fence
from server.cli import cell_move_inventory as inventory
from server.core import ch_names, org_move, pg_mirrors, shard_replaced_tables
from server.core.ch import decision_reads
from server.core.sql_literal import sql_string
from server.erasure.store.mutations import run_keeper_delete
from server.memory.domain.lineage import MOVE_STAMP_PREFIX
from server.router import moves
from server.settings import settings

MOVE_OUT = "org.move_out"
# Rows one Postgres delete batch takes.
BATCH = 5000  # not a setting: bounds one transaction's locks
# Orgs one statement of a residue read names.
ORGS_PER_READ = 1000  # not a setting: bounds one statement's list
# Deleted after the other Postgres tables and the ClickHouse statements: while they remain,
# the cell's SQL surface still leaves out the org's restricted namespaces.
_LAST = ("code_repos", "namespaces")
# The tables of a cell that record a move's work by move id, beside its unit records,
# which also name the org.
MOVE_RECORDS = ("cell_move_dirty", "cell_move_claimed", "cell_move_objects")
MOVE_TABLES = ("cell_move_units", *MOVE_RECORDS)
# How the proof names a table with an `org` column that the inventory does not class.
_UNNAMED = " (a table the move's inventory does not name)"
# A cell's row of the org as removal and a restore read it.
ROW = "SELECT state, move_id, owner, peer_cell, source_residue FROM loom.tenancy WHERE org = $1"
# The control-state keys of the org's decision move stamps (`inventory.STAMPS`): those
# under the prefix with no `/` after it, which another org, whose name starts with
# `<org>/`, holds.
_PG_STAMPS = (
    "DELETE FROM loom.control_state WHERE starts_with(key, $1::text) "
    "AND strpos(substr(key, length($1::text) + 1), '/') = 0"
)
_CH_STAMPS = (
    "startsWith(key, {prefix:String}) "
    "AND position(substring(key, length({prefix:String}) + 1), '/') = 0"
)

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

    async def one(self, sql: str, params: dict[str, Any]) -> dict[str, Any]:
        """The one row of `sql`, read with every replica's settings."""
        rows = await self.ch.query_all(sql, params, settings=self.read_settings)
        return dict(rows[0])


def source_store(cells: move.Cells) -> Store:
    return Store(
        cells.source_pg,
        cells.source_ch,
        cells.databases().source,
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
    found = await directory.latest(org)
    if found is None or found["state"] != "flipped" or found["to_cell"] != settings.cell:
        raise Refused(f"org {org!r} has no flipped move into this cell")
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


async def _pg_tables(store: Store) -> set[str]:
    """The cell's tables of the `loom` schema with an `org` column, partitions left to
    their parent."""
    rows = await store.pg.fetch(
        "SELECT c.relname FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace "
        "JOIN pg_attribute a ON a.attrelid = c.oid WHERE n.nspname = 'loom' "
        "AND c.relkind IN ('r', 'p') AND NOT c.relispartition AND a.attname = 'org' "
        "AND NOT a.attisdropped"
    )
    return {str(r["relname"]) for r in rows}


async def _ch_tables(store: Store) -> dict[str, cell_move_copy.ChTarget]:
    """The cell's ClickHouse tables with an `org` column, views and the tables content
    shards replace (`shard_replaced_tables.guarded`) left out, by logical name (`loom.x`),
    as a delete names them, read in one statement."""
    logical = {physical: alias for alias, physical in store.databases.items()}
    rows = await store.ch.query_all(
        "SELECT c.database AS db, c.table AS t, t.create_table_query AS q "
        "FROM system.columns c JOIN system.tables t ON t.database = c.database "
        "AND t.name = c.table WHERE c.database IN {dbs:Array(String)} AND c.name = 'org' "
        "AND t.engine NOT LIKE '%View'",
        {"dbs": sorted(logical)},
    )
    tables = {}
    guarded = shard_replaced_tables.guarded()
    for r in rows:
        name = f"{logical[str(r['db'])]}.{r['t']}"
        if name in guarded:
            continue
        physical = f"{ch_names.quote(str(r['db']))}.{ch_names.quote(str(r['t']))}"
        tables[name] = cell_move_copy.ChTarget(physical, " PROJECTION " in str(r["q"]))
    return tables


async def empty(store: Store, the: cell_move_copy.Move, guard: Guard) -> dict[str, Any]:
    """Delete the org's rows at `store` from every table removal empties, on the move's
    own session (`the`'s id and owner, which the cell's row of the org must name), each
    Postgres batch and ClickHouse delete after `guard()`. Each ClickHouse table is read
    once, by its clear. Returns the Postgres tables it deleted from with their row counts,
    and the ClickHouse tables it deleted from, whose deletes count nothing."""
    from server.core import pg_code_repos

    org = the.org
    pg_rows: dict[str, int] = {}
    ch_tables: list[str] = []
    pg_tables = inventory.removed(inventory.POSTGRES)
    first = [n for n in pg_tables if n not in _LAST]
    last = [n for n in pg_tables if n in _LAST]
    pg_found, ch_found = await _pg_tables(store), await _ch_tables(store)

    async def _pg(name: str) -> None:
        if name in pg_found and await _pg_holds(store.pg, name, org):
            # Each cell process drops the org's repository entries, sealed tokens
            # included, at its next read of the registry's changes.
            mark = pg_code_repos.mark if name == "code_repos" else None
            pg_rows[f"loom.{name}"] = await cell_move_copy.clear_pg(
                store.pg, the, name, batch=BATCH, before=guard, then=mark
            )

    for name in first:
        await _pg(name)
    for name in inventory.removed(inventory.CLICKHOUSE):
        table = ch_found.get(name)
        if table is not None and await cell_move_copy.clear_ch(store.ch, table, org, before=guard):
            ch_tables.append(name)
    rows, held = await delete_stamps(store, the.org, guard)
    if rows:
        pg_rows["loom.control_state"] = rows
    if held:
        ch_tables.append("loom.control_state")
    for name in last:
        await _pg(name)
    await _move_records(store, the)
    return {"postgres_rows": pg_rows, "clickhouse_tables": ch_tables}


async def delete_stamps(store: Store, org: str, guard: Guard) -> tuple[int, bool]:
    """Delete the org's decision move stamps at the cell (`inventory.STAMPS`), each after
    `guard()`: in Postgres, the authority's control state, and in ClickHouse's, which keeps
    those written before the cell moved to Postgres. A stamp holds a namespace name of the
    org, and no move at the cell reads it again; C2 holds none, so a move there of a
    decision whose move here stopped finds no stamp stored. The Postgres keys deleted, and
    whether ClickHouse held one."""
    prefix = f"{MOVE_STAMP_PREFIX}{org}/"
    rows = 0
    if await _pg_exists(store.pg, "control_state"):
        await guard()
        status = await store.pg.execute(_PG_STAMPS, prefix)
        rows = int(str(status).rsplit(" ", 1)[-1])
    table, params = store.physical("loom.control_state"), {"prefix": prefix}
    with decision_reads():
        found = await store.ch.query_one(
            f"SELECT count() AS n FROM {table} WHERE {_CH_STAMPS}", params
        )
    if found is None or not int(found["n"]):
        return rows, False
    await guard()
    await run_keeper_delete(table, where=_CH_STAMPS, params=params, ch=store.ch)
    return rows, True


async def _move_records(store: Store, the: cell_move_copy.Move) -> None:
    """The org's move records at the cell and its registry row, which the writer
    contract of `loom.orgs` takes."""
    from server.core import org_registry

    async with store.pg.transaction():
        await cell_move_copy.as_move(store.pg, the)
        # The org's unit records of every move into the cell, this one's and any other's.
        await store.pg.execute("DELETE FROM loom.cell_move_units WHERE org = $1", the.org)
        for table in MOVE_RECORDS:
            await store.pg.execute(f"DELETE FROM loom.{table} WHERE move_id = $1", the.move_id)
        await store.pg.execute("SELECT pg_advisory_xact_lock($1)", org_registry.ORGS_SEQ_LOCK)
        await store.pg.execute("DELETE FROM loom.orgs WHERE org = $1", the.org)


async def residue(store: Store, org: str) -> list[str]:
    """`residues` of one org."""
    return (await residues(store, [org])).get(org, [])


async def residues(store: Store, orgs: Sequence[str]) -> dict[str, list[str]]:
    """The tables at `store` that still hold a row of each of `orgs` on some replica, by
    org: a table removal empties, a table whose rows would have refused the move, or one the
    inventory does not name. The catalog is read once, then each table once for each batch
    of `ORGS_PER_READ` orgs. The ClickHouse tables are read on every replica; one that does
    not answer fails the read."""
    pg_found, ch_found = await _pg_tables(store), await _ch_tables(store)
    pg_read = _residue_tables(pg_found, inventory.POSTGRES)
    outer = {n for n in ch_found if not n.split(".", 1)[1].startswith(".inner")}
    ch_read = _residue_tables(outer, inventory.CLICKHOUSE)
    left: dict[str, list[str]] = {}
    for i in range(0, len(orgs), ORGS_PER_READ):
        batch = list(orgs[i : i + ORGS_PER_READ])
        for name, why in pg_read:
            for org in await _pg_orgs(store.pg, name, batch):
                left.setdefault(org, []).append(f"postgres loom.{name}{why}")
        for name, why in ch_read:
            for org in await _ch_orgs(store, ch_found[name].physical, batch):
                left.setdefault(org, []).append(f"clickhouse {name}{why}")
    return left


def _residue_tables(
    found: set[str], tables: Mapping[str, inventory.Table]
) -> list[tuple[str, str]]:
    """The tables of `found` (a store's tables with an `org` column) a residue reads, each
    with what its report adds to the table's name."""
    named = [(name, "") for name in inventory.removed(tables)]
    named += [(name, " (refused at plan)") for name in inventory.refused(tables)]
    named += [(name, _UNNAMED) for name in sorted(found - tables.keys())]
    return [(name, why) for name, why in named if name in found]


async def _pg_orgs(conn: Any, name: str, orgs: list[str]) -> list[str]:
    """Those of `orgs` with a row in `loom.<name>`, each found by one probe of its own."""
    rows = await conn.fetch(
        "SELECT o.org FROM unnest($1::text[]) AS o(org) "
        f"WHERE EXISTS (SELECT 1 FROM loom.{name} t WHERE t.org = o.org)",
        orgs,
    )
    return [str(r["org"]) for r in rows]


async def _ch_orgs(store: Store, physical: str, orgs: list[str]) -> list[str]:
    """Those of `orgs` with a row in `physical` on some replica. A security mirror is read
    for these orgs alone."""
    with pg_mirrors.reading(pg_mirrors.orgs(orgs)), decision_reads():
        rows = await store.ch.query_all(
            f"SELECT DISTINCT org FROM {store.every_replica(physical)} "
            "WHERE org IN {orgs:Array(String)}",
            {"orgs": orgs},
            settings=store.read_settings,
        )
    return [str(r["org"]) for r in rows]


async def delete_ledger(store: Store, the: cell_move_copy.Move, guard: Guard) -> int:
    """The org's Postgres erasure ledger rows at the cell, in batches, last: once they are
    gone nothing at the cell records what its erasures of the org did."""
    if not await _pg_exists(store.pg, inventory.LEDGER):
        return 0
    return await cell_move_copy.clear_pg(store.pg, the, inventory.LEDGER, batch=BATCH, before=guard)


# --- The audit anchor ---------------------------------------------------------------------


def anchor_digest(days: list[dict[str, Any]]) -> str:
    """SHA-256 over each day's date, distinct row count and row digest, in day order."""
    lines = "".join(f"{d['day']} {d['rows']} {d['digest']}\n" for d in days)
    return hashlib.sha256(lines.encode("ascii")).hexdigest()


def fold_days(windows: list[tuple[datetime, int, str]]) -> list[dict[str, Any]]:
    """Each UTC day of `windows` (start, distinct row count and digest, in start order),
    holding the windows that start in it: its date, the sum of their counts and SHA-256
    over their starts, counts and digests in order."""
    by_day: dict[str, list[tuple[datetime, int, str]]] = {}
    for window in windows:
        by_day.setdefault(window[0].date().isoformat(), []).append(window)
    days = []
    for day, held in by_day.items():
        lines = "".join(f"{start.isoformat()} {n} {digest}\n" for start, n, digest in held)
        days.append(
            {
                "day": day,
                "rows": sum(n for _, n, _ in held),
                "digest": hashlib.sha256(lines.encode("ascii")).hexdigest(),
            }
        )
    return days


async def audit_days(store: Store, org: str, t: datetime, window_s: int) -> list[dict[str, Any]]:
    """The org's audit rows at the cell dated before `t`, by day (`fold_days`) of the
    audit checkpoint windows of `window_s` seconds that hold one: one grouped read lists
    the windows, then one read per window, so a read holds one window's hashes, counts its
    distinct row hashes and digests them in any order, each read on every replica. The
    last window ends at `t`."""
    from server.insights.domain.audit_checkpoints import rows_digest_sql

    log = store.every_replica(store.physical("loom.audit_log"))
    rows = await store.ch.query_all(
        f"SELECT intDiv(toUnixTimestamp(ts), {{w:UInt32}}) * {{w:UInt32}} AS start FROM {log} "
        "WHERE org = {org:String} AND ts < toDateTime64({t:String}, 3, 'UTC') "
        "GROUP BY start ORDER BY start",
        {"org": org, "t": _ms(t), "w": window_s},
        settings=store.read_settings,
    )
    windows = []
    for r in rows:
        start = datetime.fromtimestamp(int(r["start"]), UTC)
        end = min(start + timedelta(seconds=window_s), t)
        found = await store.one(
            "SELECT uniqExact(row_hash) AS n, "
            f"{rows_digest_sql('row_hash', 'groupUniqArray')} AS digest "
            f"FROM {log} WHERE org = {{org:String}} AND ts >= toDateTime64({{s:String}}, 3, "
            "'UTC') AND ts < toDateTime64({e:String}, 3, 'UTC')",
            {"org": org, "s": _ms(start), "e": _ms(end)},
        )
        windows.append((start, int(found["n"]), str(found["digest"])))
    return fold_days(windows)


def _ms(value: datetime) -> str:
    """A time as ClickHouse reads it, to the millisecond, the precision of `audit_log.ts`."""
    return value.astimezone(UTC).strftime("%Y-%m-%d %H:%M:%S.%f")[:-3]


async def write_move_out(store: Store, the: cell_move_copy.Move, to_cell: str, t: datetime) -> bool:
    """C1's `org.move_out` row, written once: the move, C2, T, the audit checkpoint
    window and the org's audit days before T with their digest. False when C1 holds it
    already. The backups removal waits for started an hour after T, past the audit
    checkpoints' grace, so every row of the org dated before T has landed by now."""
    from server.core.ch_writes import committed_insert_settings
    from server.observability import audit

    log = store.every_replica(store.physical("loom.audit_log"))
    found = await store.one(
        f"SELECT count() AS n FROM {log} WHERE org = {{org:String}} "
        "AND event_type = {e:String} AND request_id = {m:String}",
        {"org": the.org, "e": MOVE_OUT, "m": the.move_id},
    )
    if int(found["n"]):
        return False
    t = t.replace(microsecond=t.microsecond // 1000 * 1000)
    window_s = int(settings.audit_checkpoint_window_seconds)
    days = await audit_days(store, the.org, t, window_s)
    row = audit.audit_row(
        MOVE_OUT,
        the.org,
        "-",
        f"cli:cell move {the.move_id}",
        {
            "move_id": the.move_id,
            "to_cell": to_cell,
            "t": t.isoformat(),
            "window_s": window_s,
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


async def _own(cells: move.Cells, the: cell_move_copy.Move, found: dict[str, Any]) -> bool:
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
    # Removal runs with the target's configuration, so this cell is the move's target.
    return (
        f"this cell's row of {org!r} is not `held` under this removal: a restore of this "
        f"cell stopped the move; run `{moves.recover_command(org, str(settings.cell))}`"
    )


def target_guard(cells: move.Cells, the: cell_move_copy.Move) -> Guard:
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
    checked = await directory.check(org, str(cells.source.cell), str(settings.cell))
    await move.check_stores(cells, checked)
    found = checked["move"]
    if found is None:
        last = await directory.latest(org)
        if last is not None and last["state"] == "done" and last["to_cell"] == settings.cell:
            await _end_at_target(cells, cell_move_copy.Move(last["move_id"], last["owner"], org))
            return {"org": org, "move_id": last["move_id"], "state": "done"}
        raise Refused(f"org {org!r} has no flipped move into this cell")
    if (found["from_cell"], found["to_cell"]) != (cells.source.cell, settings.cell):
        raise Refused(f"move {found['move_id']} of {org!r} is not from the source to here")
    if found["state"] == "aborted":
        raise Refused(f"move {found['move_id']} is aborted; run `loom cell move abort` to end it")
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
    the = cell_move_copy.Move(taken["move_id"], owner["owner"], org)
    source = source_store(cells)
    guard = target_guard(cells, the)
    result: dict[str, Any] = {"org": org, "move_id": the.move_id, "owner": the.owner}
    if not await _own(cells, the, taken):
        t = datetime.fromisoformat(taken["flipped_at"])
        result["anchor_written"] = await write_move_out(source, the, settings.cell, t)
        await directory.call("POST", f"/{the.move_id}/removing", {"owner": the.owner})
        result["content_dropped"] = await cell_move_content.leave(cells, the, guard)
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
    # The move holds both cells until it is done, so no other move's fence is dropped.
    await move.drop_fences(cells)
    done = await directory.call("POST", f"/{the.move_id}/done", {"owner": the.owner})
    await _end_at_target(cells, the)
    return {**result, "state": done["state"]}


async def _end_at_target(cells: move.Cells, the: cell_move_copy.Move) -> None:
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

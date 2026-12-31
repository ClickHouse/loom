"""The source cell's ClickHouse fence of `loom cell move apply` (docs/architecture/cells.md,
"Moving an org"): a `CHECK` constraint named after the move and its run on every table the
inventory classes `fenced`, which refuses every insert of the org's rows from then on, and
the reads the apply waits on around it.

A constraint is checked only by an insert, never by a mutation or a lightweight update, so
the apply also waits for every unfinished mutation that names the org (`mutations`). An
insert that started before its replica took the constraint can still pass: `settle` waits
for every insert running when the constraint was verified, and flushes the async insert
queues. On several servers every read goes through `clusterAllReplicas` and every
replica must answer; a `Replicated` database carries each `ALTER` to every replica.
"""

from __future__ import annotations

import asyncio
import re
import time
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any

from server.core import ch_names, pg_mirrors
from server.core.sql_literal import sql_string

# How often a wait reads again.
POLL_S = 0.5  # not a setting: a poll interval
_ENGINES_LEFT_OUT = ("KeeperMap", "View", "MaterializedView", "Dictionary")


class FenceFailed(Exception):
    """The fence could not be put up or proved within the time it was given."""


@dataclass(frozen=True)
class Side:
    """One cell's ClickHouse as the fence reads it: its client, its cluster when it runs
    on several servers ('' on one), and its servers' count."""

    client: Any
    cluster: str = ""
    servers: int = 1

    def system(self, table: str) -> str:
        """A system table on every server of the cell."""
        return self.table(f"system.{table}")

    def table(self, physical: str) -> str:
        """A table (`db.t`) on every server of the cell."""
        if self.cluster:
            return f"clusterAllReplicas({sql_string(self.cluster)}, {physical})"
        return physical

    @property
    def read_settings(self) -> dict[str, Any]:
        return {"skip_unavailable_shards": 0} if self.cluster else {}

    def on_cluster(self) -> str:
        return f" ON CLUSTER {ch_names.quote(self.cluster)}" if self.cluster else ""


async def side(client: Any, cluster: str) -> Side:
    """`client`'s cell as the fence reads it: on several servers when `cluster` lists more
    than one."""
    if not cluster:
        return Side(client)
    rows = await client.query_all(
        "SELECT count() AS n FROM system.clusters WHERE cluster = {c:String}", {"c": cluster}
    )
    servers = int(rows[0]["n"]) if rows else 0
    return Side(client, cluster, servers) if servers > 1 else Side(client)


def name(move_id: str, owner: str) -> str:
    """The constraint of one run of a move: a takeover's names its own run."""
    return f"{prefix(move_id)}{owner[:12]}"


def prefix(move_id: str) -> str:
    """What every constraint of a move's runs starts with."""
    return f"loom_out_{move_id[:12]}_"


@dataclass(frozen=True)
class Fenced:
    """A table the fence guards, by its database and name at the source."""

    database: str
    table: str
    engine: str

    @property
    def physical(self) -> str:
        return f"{ch_names.quote(self.database)}.{ch_names.quote(self.table)}"


async def tables(c1: Side, names: Iterable[str], databases: dict[str, str]) -> list[Fenced]:
    """The tables of `names` (`alias.table`, each `fenced`) that the source holds, with
    their engines, less those a constraint cannot guard (KeeperMap, views)."""
    wanted: dict[str, set[str]] = {}
    for logical in names:
        alias, table = logical.split(".", 1)
        wanted.setdefault(databases[alias], set()).add(table)
    out: list[Fenced] = []
    for database, names_in in sorted(wanted.items()):
        rows = await c1.client.query_all(
            "SELECT name, engine FROM system.tables WHERE database = {db:String} "
            "AND name IN {names:Array(String)} ORDER BY name",
            {"db": database, "names": sorted(names_in)},
        )
        out.extend(
            Fenced(database, str(r["name"]), str(r["engine"]))
            for r in rows
            if not str(r["engine"]).startswith(_ENGINES_LEFT_OUT)
        )
    return out


async def add(c1: Side, fenced: list[Fenced], constraint: str, org: str) -> None:
    """Put the constraint on every table: each insert of `org`'s rows fails from then on.
    The mover's statement guard knows C2's security mirrors by name, and a C1 table of the
    same name is not C2's mirror: a constraint writes no row, so it passes as a mirror's
    writer (`publishing()`)."""
    with pg_mirrors.publishing():
        for t in fenced:
            await c1.client.execute(
                f"ALTER TABLE {t.physical} ADD CONSTRAINT IF NOT EXISTS {constraint} "
                f"CHECK org != {sql_string(org)}",
                settings={"alter_sync": 2},
            )


async def unproved(c1: Side, fenced: list[Fenced], constraint: str) -> list[str]:
    """The tables some server of the source does not yet show the constraint on."""
    if not fenced:
        return []
    rows = await c1.client.query_all(
        f"SELECT database, name, uniqExact(hostName()) AS servers FROM {c1.system('tables')} "
        "WHERE (database, name) IN {keys:Array(Tuple(String, String))} "
        "AND position(create_table_query, {c:String}) > 0 GROUP BY database, name",
        {"keys": [(t.database, t.table) for t in fenced], "c": f"CONSTRAINT {constraint} "},
        settings=c1.read_settings,
    )
    shown = {(str(r["database"]), str(r["name"])) for r in rows if int(r["servers"]) >= c1.servers}
    return [t.physical for t in fenced if (t.database, t.table) not in shown]


async def prove(c1: Side, fenced: list[Fenced], constraint: str, seconds: float) -> None:
    """Wait until every server shows the constraint on every table; FenceFailed naming
    the tables past `seconds`."""
    deadline = time.monotonic() + seconds
    while missing := await unproved(c1, fenced, constraint):
        if time.monotonic() >= deadline:
            raise FenceFailed(f"the constraint is not on every server of {', '.join(missing)}")
        await asyncio.sleep(POLL_S)


async def settle(c1: Side, seconds: float) -> None:
    """Wait for every insert running on any server now, and flush the async insert
    queues, so no insert that started before a server took the constraint lands after
    this returns; FenceFailed past `seconds`."""
    deadline = time.monotonic() + seconds
    running = await _inserts(c1)
    await c1.client.execute(
        f"SYSTEM FLUSH ASYNC INSERT QUEUE{c1.on_cluster()}",
        settings={"max_execution_time": max(1, int(seconds))},
    )
    while running & await _inserts(c1):
        if time.monotonic() >= deadline:
            raise FenceFailed("inserts that started before the constraint are still running")
        await asyncio.sleep(POLL_S)


async def _inserts(c1: Side) -> set[str]:
    rows = await c1.client.query_all(
        f"SELECT query_id FROM {c1.system('processes')} "
        "WHERE query_kind = 'Insert' AND query_id != queryID()",
        settings=c1.read_settings,
    )
    return {str(r["query_id"]) for r in rows}


async def sync(side_: Side, fenced: Iterable[Fenced], seconds: float) -> None:
    """Every part any replica acknowledged is on every replica: `SYSTEM SYNC REPLICA ...
    LIGHTWEIGHT` on each replicated table. One server, and a shared engine (read with
    `select_sequential_consistency`), need none."""
    if not side_.cluster:
        return
    for t in fenced:
        if t.engine.startswith("Replicated"):
            await side_.client.execute(
                f"SYSTEM SYNC REPLICA{side_.on_cluster()} {t.physical} LIGHTWEIGHT",
                settings={
                    "max_execution_time": max(1, int(seconds)),
                    "receive_timeout": max(1, int(seconds)),
                    # 'none' fails as 'throw' does for a server that did not finish,
                    # whatever a profile says, but sends no status rows first: an error
                    # after them comes mid-body over HTTP, which the client takes for a
                    # dropped connection and sends the statement again
                    # (`org_content.drop_cache`).
                    "distributed_ddl_output_mode": "none",
                    "distributed_ddl_task_timeout": max(1, int(seconds)),
                },
            )


async def shown(c1: Side, databases: Iterable[str], move_id: str) -> dict[str, set[str]]:
    """Every constraint of the move's runs some server of the source shows, by table."""
    found: dict[str, set[str]] = {}
    rows = await c1.client.query_all(
        f"SELECT DISTINCT database, name, create_table_query FROM {c1.system('tables')} "
        "WHERE database IN {dbs:Array(String)} AND position(create_table_query, {p:String}) > 0",
        {"dbs": sorted(set(databases)), "p": prefix(move_id)},
        settings=c1.read_settings,
    )
    pattern = re.compile(r"CONSTRAINT `?(" + re.escape(prefix(move_id)) + r"[0-9a-f]+)`?")
    for r in rows:
        physical = f"{ch_names.quote(str(r['database']))}.{ch_names.quote(str(r['name']))}"
        found.setdefault(physical, set()).update(pattern.findall(str(r["create_table_query"])))
    return found


async def moves_shown(c1: Side, databases: Iterable[str]) -> set[str]:
    """The id prefix of every move whose constraint some server of the cell shows: what
    `drop` takes for a move whose full id the cell no longer records."""
    rows = await c1.client.query_all(
        f"SELECT DISTINCT create_table_query AS q FROM {c1.system('tables')} "
        "WHERE database IN {dbs:Array(String)} AND position(create_table_query, 'loom_out_') > 0",
        {"dbs": sorted(set(databases))},
        settings=c1.read_settings,
    )
    pattern = re.compile(r"CONSTRAINT `?loom_out_([0-9a-f]{12})_")
    return {m for r in rows for m in pattern.findall(str(r["q"]))}


# How long a drop that no write waits on (an abort's, removal's, a restore's) runs.
DROP_S = 300.0  # not a setting: one statement's bound per server


async def drop(c1: Side, databases: Iterable[str], move_id: str, seconds: float) -> None:
    """Drop every constraint of the move's runs from the source's tables, again until no
    server shows one; FenceFailed when one is still shown past `seconds`."""
    deadline = time.monotonic() + seconds
    found = await shown(c1, databases, move_id)
    while found:
        with pg_mirrors.publishing():  # as `add`'s
            for physical, constraints in sorted(found.items()):
                for constraint in sorted(constraints):
                    await c1.client.execute(
                        f"ALTER TABLE {physical} DROP CONSTRAINT IF EXISTS {constraint}",
                        settings={"alter_sync": 2},
                    )
        await asyncio.sleep(POLL_S if c1.cluster else 0)
        found = await shown(c1, databases, move_id)
        if found and time.monotonic() >= deadline:
            raise FenceFailed(f"a constraint of the move is still on {', '.join(sorted(found))}")


async def mutations(side_: Side, databases: Iterable[str], org: str) -> list[str]:
    """The unfinished mutations on the cell's tables whose command names `org`'s quoted
    literal (another org's command quoting it only makes a wait longer), each as
    `<database>.<table> <mutation_id>`."""
    rows = await side_.client.query_all(
        f"SELECT DISTINCT database, table, mutation_id FROM {side_.system('mutations')} "
        "WHERE NOT is_done AND database IN {dbs:Array(String)} "
        "AND position(command, {lit:String}) > 0 ORDER BY database, table, mutation_id",
        {"dbs": sorted(set(databases)), "lit": sql_string(org)},
        settings=side_.read_settings,
    )
    return [f"{r['database']}.{r['table']} {r['mutation_id']}" for r in rows]

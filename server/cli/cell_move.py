"""`loom cell move plan|precopy|status|abort`: move an org X's rows from the cell that
holds it (C1) to another cell (C2), run with C2's own configuration and C1's env file
(`--source-env`). The steps, the exit codes and why each check exists are in
docs/architecture/cells.md, "Precopy". `precopy` refuses in this build (`RECEIPT_HOLD`);
its steps are `precopy` below.
"""

from __future__ import annotations

import argparse
import asyncio
import io
import json
import secrets
import sys
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import quote, urlencode

import httpx
from pydantic import ValidationError

from server.cli import cell as cell_cli
from server.cli import cell_each_state, cell_move_copy
from server.cli import cell_move_inventory as inventory
from server.cli._ch import reads, run_connected, writes
from server.cli.cell_update_config import GivenSettings
from server.cli.copy_units import READ_SETTINGS
from server.core import (
    cell,
    cell_ch,
    ch,
    ch_errors,
    ch_names,
    instances,
    org_move,
    org_registry,
    pg,
    pg_instances,
    provider_process,
)
from server.core.ch import ExternalCHClient
from server.settings import Settings, settings
from server.settings._live import coerce

REQUEST_S = 30.0  # not a setting: one directory call
# A source env file past this is not one.
_ENV_BYTES = 1 << 20  # not a setting: a bound on one CLI input
# What the source's env file names for its stores, so none is taken from a default.
_SOURCE_NAMES = ("LOOM_CELL", "LOOM_PG_DSN", "LOOM_CH_HOST")
MOVES = "/cells/v1/operator/moves"
_TENANCY = "SELECT state, move_id, owner, peer_cell FROM loom.tenancy WHERE org = $1"
# Why `precopy` refuses: a copy at C2 would outlive an erasure's receipt at C1.
RECEIPT_HOLD = (
    "an erasure at the source cell would complete its receipt while this cell still holds "
    "the erased rows' copy; precopy runs once an erasure's receipt waits for the move's next "
    "pass, which lands with `loom cell move apply`"
)
# An abort's sweeps of this cell before it stops (exit 5).
SWEEPS = 3  # not a setting: rows a third sweep finds come from a run that still writes


class Refused(Exception):
    """A move cannot start or go on as asked (exit 2); a refusal of `plan`'s checks
    changed nothing."""


class StoreUnopened(Exception):
    """A cell's store did not open; names the store and the error's type, never a value
    from the cell's settings (exit 4)."""


@dataclass
class Cells:
    """Both cells' stores, open for one command."""

    source: Settings
    source_pg: Any
    target_pg: Any
    source_ch: Any
    target_ch: Any

    def databases(self) -> cell_move_copy.Databases:
        return cell_move_copy.Databases(
            source={
                ch_names.SCHEMA: str(self.source.ch_database),
                ch_names.TELEMETRY: str(self.source.ch_telemetry_database),
            },
            target={
                ch_names.SCHEMA: ch_names.database(),
                ch_names.TELEMETRY: ch_names.telemetry_database(),
            },
        )


# --- The router ---------------------------------------------------------------------------


class Directory:
    """The router's move routes, under the operator credential."""

    def __init__(self, router: httpx.URL) -> None:
        self._router = router

    async def call(self, method: str, path: str, body: dict[str, Any] | None = None) -> Any:
        async with httpx.AsyncClient(trust_env=self._router.scheme == "https") as client:
            answer = await client.request(
                method,
                cell_cli.at(self._router, MOVES + path),
                headers={"Authorization": f"Bearer {settings.router_operator_token}"},
                json=body,
                timeout=httpx.Timeout(REQUEST_S, connect=5.0),
            )
        said = cell_cli.router_answer(answer, {}, cell_cli.OPERATOR_REFUSALS)
        if said is None:
            raise RuntimeError(cell_cli.not_the_router(answer))
        # A 404 without the code is a router replica of an earlier build, which serves no
        # move route: the outcome of a step it answered is unknown, not refused.
        if answer.status_code == 404 and said.get("code") != "NO_SUCH_MOVE":
            raise RuntimeError(f"a router replica is not upgraded: it does not serve {MOVES}")
        if answer.status_code in (404, 409):
            raise Refused(f"the router refused ({answer.status_code}): {said['error']}")
        if answer.status_code != 200:
            raise RuntimeError(f"the router answered {answer.status_code}: {said['error']}")
        return said

    async def check(self, org: str, from_cell: str, to_cell: str) -> dict[str, Any]:
        """The directory's record of X, of both cells and of X's move that has not ended
        (`server.router.moves.check`)."""
        asked = urlencode({"org": org, "from_cell": from_cell, "to_cell": to_cell})
        return dict(await self.call("GET", f"/check?{asked}"))


def new_owner(kind: str) -> dict[str, str]:
    """A run's owner record: a fresh id, its kind, and the process tag its Postgres
    sessions carry as `application_name` and its ClickHouse statements in
    `http_user_agent`, which a takeover ends them by."""
    tag = provider_process.participant_tag(provider_process.process_identity())
    return {"owner": secrets.token_hex(16), "kind": kind, "process": tag}


async def claim(
    cells: Cells, directory: Directory, move: dict[str, Any], owner: dict[str, str]
) -> Any:
    """Take `move` over for `owner`, end the Postgres sessions and the ClickHouse
    statements of every owner it replaced on both cells, and tell the router they were
    waited for."""
    move_id = move["move_id"]
    taken = await directory.call(
        "POST", f"/{move_id}/owner", {"expected_owner": move["owner"], "owner": owner}
    )
    if not taken["unwaited"]:
        return taken
    for gone in taken["unwaited"]:
        process = taken["owners"].get(gone, {}).get("process", "")
        if not process:
            continue
        for conn in (cells.source_pg, cells.target_pg):
            await end_sessions(conn, process)
        for client, cluster in (
            (cells.source_ch, str(cells.source.ch_cluster)),
            (cells.target_ch, str(settings.ch_cluster)),
        ):
            await end_statements(client, process, cluster)
    return await directory.call(
        "POST", f"/{move_id}/waited", {"owner": owner["owner"], "handled": taken["unwaited"]}
    )


# --- Checks -------------------------------------------------------------------------------


def _args_problem(org: str, to: str | None = None) -> str:
    """What is wrong with a command's org, its `--to` cell (`status` names none) or this
    cell's configuration; '' for nothing."""
    if cell.named_org(org) is None:
        return "--org names a nonempty Postgres org"
    if not settings.cell:
        return "run it with the target cell's own configuration (LOOM_CELL set)"
    if to is not None and to != settings.cell:
        return f"run it with the target cell's configuration: set LOOM_CELL={to}"
    if not pg.enabled() or not settings.pg_dsn:
        return "a move needs LOOM_STORAGE_AUTHORITY=postgres and the cell's LOOM_PG_DSN"
    return ""


def read_source(path: Path) -> Settings:
    """C1's settings from its env file alone: each `LOOM_*` name the file sets, checked as
    the server checks it. The file is read as a private input (the user's own, mode 0600,
    in a directory only the user opens); no error names a value from it."""
    from dotenv import dotenv_values

    try:
        text = cell_each_state.read_private(path, _ENV_BYTES).decode("utf-8")
    except (OSError, ValueError):
        raise Refused(
            f"{path}: not readable as a private file (the user's own, mode 0600, in a "
            "directory only the user opens)"
        ) from None
    values = dotenv_values(stream=io.StringIO(text), interpolate=False)
    if missing := [k for k in _SOURCE_NAMES if not values.get(k)]:
        raise Refused(f"{path} sets no {', '.join(missing)}")
    fields: dict[str, Any] = {}
    for key, value in values.items():
        name = key.removeprefix("LOOM_").lower()
        if key.startswith("LOOM_") and name in Settings.model_fields and value is not None:
            try:
                fields[name] = coerce(Settings, name, value)
            except ValidationError:
                raise Refused(f"{path}: {key} has an invalid value") from None
    try:
        source = GivenSettings(**fields)
    except ValidationError:
        raise Refused(f"{path}: invalid settings; check the setting constraints") from None
    if source.cell == settings.cell:
        raise Refused(f"{path} names no other cell (LOOM_CELL) than this one")
    if not source.pg_dsn or source.pg_dsn == settings.pg_dsn:
        raise Refused(f"{path} names no other Postgres (LOOM_PG_DSN) than this cell's")
    store = ("ch_host", "ch_port", "ch_database", "ch_telemetry_database")
    if all(getattr(source, k) == getattr(settings, k) for k in store):
        raise Refused(f"{path} names no other ClickHouse (LOOM_CH_*) than this cell's")
    return source


def _directory_refusal(cells: Cells, org: str, found: dict[str, Any]) -> str:
    """Why the directory's record of X and its move refuses a move of X from C1 to this
    cell now ('' when it does not)."""
    source = str(cells.source.cell)
    if found["state"] != "active":
        return (
            f"org {org!r} is {found['state'] or 'not in the directory'}: only an active org moves"
        )
    move = found["move"]
    if move is not None and (move["from_cell"], move["to_cell"]) != (source, settings.cell):
        return f"move {move['move_id']} of {org!r} goes elsewhere; abort it first"
    if move is not None and move["state"] != "open":
        return f"move {move['move_id']} is {move['state']}; run `loom cell move abort` to end it"
    if found["cell"] != source:
        return f"org {org!r} is placed on {found['cell']!r}, not on the source cell {source!r}"
    # Before the first `precopy`: what the router's open would refuse (a cell that does not
    # serve, a closed or full target, a cell in another move).
    return str(found["refusal"])


async def _stores(cells: Cells, found: dict[str, Any]) -> None:
    """Each cell's Postgres and ClickHouse record the deployment id the directory records
    for that cell: the stores the two configurations name are the cells' own."""
    databases = cells.databases()
    source_db, target_db = databases.source[ch_names.SCHEMA], databases.target[ch_names.SCHEMA]
    for name, conn, client, database in (
        (str(cells.source.cell), cells.source_pg, cells.source_ch, source_db),
        (str(settings.cell), cells.target_pg, cells.target_ch, target_db),
    ):
        recorded = found["cells"].get(name)
        if recorded is None:
            raise Refused(f"the directory has no cell {name!r}")
        expected = str(recorded["deployment_id"])
        if str(await conn.fetchval("SELECT deployment_id FROM loom.authority")) != expected:
            raise Refused(f"cell {name}'s Postgres records another deployment than the router's")
        row = await client.query_one(
            f"SELECT deployment_id FROM {ch_names.quote(database)}.storage_authority FINAL "
            "SETTINGS select_sequential_consistency = 1"
        )
        if row is None or str(row["deployment_id"]) != expected:
            raise Refused(f"cell {name}'s ClickHouse records another deployment than the router's")


async def _versions(cells: Cells) -> dict[str, Any]:
    """The two cells' Postgres majors and ClickHouse versions, refused when C2 runs an
    older Postgres major or another ClickHouse version, or a live process of either cell
    runs a build that does not read a move's states."""
    majors = [await cell_move_copy.pg_major(c) for c in (cells.source_pg, cells.target_pg)]
    if majors[1] < majors[0]:
        raise Refused(f"the target runs Postgres {majors[1]}, older than the source's {majors[0]}")
    versions = [
        str((await c.query_one("SELECT version() AS v"))["v"])
        for c in (cells.source_ch, cells.target_ch)
    ]
    if versions[0] != versions[1]:
        raise Refused(
            f"the cells run ClickHouse {versions[0]} and {versions[1]}; a move needs one version"
        )
    for name, conn in ((cells.source.cell, cells.source_pg), (settings.cell, cells.target_pg)):
        _, _, lowest = await pg_instances.below(
            org_move.READER_MIGRATION,
            org_move.READER_MIGRATION,
            live_s=instances.live_window_s(),
            conn=conn,
        )
        if lowest is not None:
            raise Refused(
                f"a live process of cell {name} runs a build before migration "
                f"{org_move.READER_MIGRATION}, which reads a move's states; upgrade it first"
            )
    return {"pg_format": "binary" if majors[0] == majors[1] else "text", "majors": majors}


async def _holds(cells: Cells, org: str, move_id: str = "") -> None:
    """C1 holds X, and C2 holds it nowhere but as this move's (or an earlier move's)
    copy."""
    source = await cells.source_pg.fetchrow(_TENANCY, org)
    if source is None or source["state"] != org_move.HELD:
        raise Refused(f"the source cell does not hold org {org!r} as `held`")
    if source["move_id"] not in (None, move_id):
        raise Refused(f"the source cell's row of {org!r} names move {source['move_id']}")
    target = await cells.target_pg.fetchrow(_TENANCY, org)
    if target is not None and target["state"] not in ("moved", "incoming"):
        raise Refused(f"this cell holds org {org!r} as {target['state']!r}")


async def _has_rows(cells: Cells, org: str, store: str, name: str) -> bool:
    if store == "clickhouse" and inventory.CLICKHOUSE[name].rule == inventory.MIRROR:
        # A security mirror holds the rows its Postgres head of the same name commits. Read
        # the head at C1: the mirror guard would hold a read of C1's mirror to this cell's
        # deliveries.
        store, name = "postgres", name.split(".", 1)[1]
    if store == "postgres":
        return bool(
            await cells.source_pg.fetchval(
                f"SELECT EXISTS (SELECT 1 FROM loom.{name} WHERE org = $1)", org
            )
        )
    alias, table = name.split(".", 1)
    physical = f"{ch_names.quote(cells.databases().source[alias])}.{ch_names.quote(table)}"
    row = await cells.source_ch.query_one(
        f"SELECT count() AS n FROM (SELECT 1 FROM {physical} WHERE org = {{org:String}} LIMIT 1) "
        f"SETTINGS {READ_SETTINGS}",
        {"org": org, "threads": 1},
    )
    return bool(int(row["n"]))


async def _blockers(cells: Cells, org: str) -> list[str]:
    """X's rows in a table a move refuses, or whose copy rule this build lacks."""
    found = []
    for store, tables in (("postgres", inventory.POSTGRES), ("clickhouse", inventory.CLICKHOUSE)):
        waits = inventory.waiting(tables, inventory.COPIED)
        refused = {n for n, t in tables.items() if t.klass == "refused"}
        for name in sorted(waits.keys() | refused):
            if tables[name].finder != inventory.BY_ORG:
                continue
            if await _has_rows(cells, org, store, name):
                why = f"waits on the {waits[name]} rule" if name in waits else "stops a move"
                found.append(f"{store} {name}: holds rows of {org!r} and {why}")
    return found


async def _tables(
    cells: Cells,
) -> tuple[list[cell_move_copy.PgTable], list[cell_move_copy.ChTable]]:
    """Every table precopy copies, as both cells store it."""
    pg_tables = []
    for name in inventory.copied_now(inventory.POSTGRES, inventory.PRECOPIED):
        children = sorted(c for c, t in inventory.POSTGRES.items() if t.parent == name)
        pg_tables.append(
            await cell_move_copy.pg_table(cells.source_pg, cells.target_pg, name, children)
        )
    ch_tables = []
    for name in inventory.copied_now(inventory.CLICKHOUSE, inventory.PRECOPIED):
        staged = inventory.CLICKHOUSE[name].rule == inventory.STAGED
        ch_tables.append(
            await cell_move_copy.ch_table(
                cells.source_ch, cells.target_ch, name, cells.databases(), staged=staged
            )
        )
    return pg_tables, ch_tables


@dataclass
class Planned:
    """What `plan`'s checks found: X's move that has not ended (None before the first
    `precopy`), the Postgres copy format and majors, and every table precopy copies."""

    move: dict[str, Any] | None
    pg_format: str
    majors: list[int]
    pg_tables: list[cell_move_copy.PgTable]
    ch_tables: list[cell_move_copy.ChTable]

    def answer(self, org: str, source: str) -> dict[str, Any]:
        return {
            "org": org,
            "from_cell": source,
            "to_cell": settings.cell,
            "move_id": self.move["move_id"] if self.move else None,
            "pg_format": self.pg_format,
            "majors": self.majors,
            "postgres_tables": len(self.pg_tables),
            "clickhouse_tables": len(self.ch_tables),
        }


async def plan(cells: Cells, directory: Directory, org: str) -> Planned:
    """Every check a move makes before it changes anything; `Refused` names the first."""
    found = await directory.check(org, str(cells.source.cell), str(settings.cell))
    if reason := _directory_refusal(cells, org, found):
        raise Refused(reason)
    await _stores(cells, found)
    versions = await _versions(cells)
    move = found["move"]
    await _holds(cells, org, move["move_id"] if move else "")
    if blockers := await _blockers(cells, org):
        raise Refused("; ".join(blockers))
    pg_tables, ch_tables = await _tables(cells)
    return Planned(move, versions["pg_format"], versions["majors"], pg_tables, ch_tables)


# --- Tenancy rows -------------------------------------------------------------------------


async def _write_tenancy(conn: Any, sql: str, *args: Any) -> str:
    """One write of a tenancy row, under the writer contract of `loom.orgs`: the seq lock,
    then a fresh `change_seq` ($1 of `sql`)."""
    async with conn.transaction():
        await conn.execute("SELECT pg_advisory_xact_lock($1)", org_registry.ORGS_SEQ_LOCK)
        seq = await conn.fetchval("SELECT nextval('loom.orgs_change_seq')")
        return str(await conn.execute(sql, seq, *args))


async def mark_source(conn: Any, org: str, move_id: str, owner: str) -> None:
    status = await _write_tenancy(
        conn,
        "UPDATE loom.tenancy SET move_id = $3, owner = $4, change_seq = $1, state_at = now() "
        "WHERE org = $2 AND state = 'held' AND (move_id IS NULL OR move_id = $3)",
        org,
        move_id,
        owner,
    )
    if status != "UPDATE 1":
        raise Refused(f"the source cell's row of {org!r} changed; run `plan` again")


async def mark_target(conn: Any, org: str, move_id: str, owner: str, source: str) -> None:
    status = await _write_tenancy(
        conn,
        "INSERT INTO loom.tenancy AS t (org, state, move_id, owner, peer_cell, state_at, "
        "change_seq) VALUES ($2, 'incoming', $3, $4, $5, now(), $1) "
        "ON CONFLICT (org) DO UPDATE SET state = 'incoming', move_id = $3, owner = $4, "
        "peer_cell = $5, peer_host = NULL, state_at = now(), change_seq = $1 "
        "WHERE t.state = 'moved' OR (t.state = 'incoming' AND t.move_id = $3)",
        org,
        move_id,
        owner,
        source,
    )
    if status != "INSERT 0 1":
        raise Refused(f"this cell's row of {org!r} is another move's; run `plan` again")


async def end_sessions(conn: Any, process: str) -> int:
    """End the Postgres sessions a replaced owner's process holds, so none of its
    statements outlives the takeover."""
    return int(
        await conn.fetchval(
            "SELECT count(pg_terminate_backend(pid)) FROM pg_stat_activity "
            "WHERE application_name = $1 AND pid <> pg_backend_pid()",
            process,
        )
    )


async def end_statements(client: Any, process: str, cluster: str) -> None:
    """End the ClickHouse statements whose `http_user_agent` carries a replaced owner's
    process tag, on every server of `cluster` when it lists several, then read that none
    still runs there."""
    where = "WHERE position(http_user_agent, {tag:String}) > 0"
    params = {"tag": process}
    if (await cell_ch.read_topology(client, cluster=cluster)).multi:
        await client.execute(
            f"KILL QUERY ON CLUSTER {ch_names.quote(cluster)} {where} SYNC",
            params,
            settings={"distributed_ddl_output_mode": "throw"},
        )
        processes = f"clusterAllReplicas('{cluster}', system.processes)"
    else:
        try:
            await client.execute(f"KILL QUERY {where} SYNC", params)
        except Exception as e:
            # A replaced owner has usually exited, and from 26.12 a KILL that matches
            # nothing raises (`kill_throw_if_noop`, which older servers do not know).
            if ch_errors.error_code(e) != ch_errors.NOTHING_TO_KILL_CODE:
                raise
        processes = "system.processes"
    left = await client.query_one(f"SELECT count() AS n FROM {processes} {where}", params)
    if left is None or int(left["n"]):
        raise RuntimeError("a replaced run's ClickHouse statements still run after KILL QUERY")


# --- Commands -----------------------------------------------------------------------------


async def precopy(cells: Cells, directory: Directory, org: str, *, threads: int) -> dict[str, Any]:
    """Open the move or take it over, mark both tenancy rows, clear X at C2 on the move's
    first pass and copy every table, each recorded unit C1 no longer lists deleted at C2;
    a ClickHouse unit's reads take `threads`. Answers the units copied and, of them, the
    ones left unrecorded for the next pass or the delta after the hold, as `status` counts
    them. `cmd_precopy` refuses before it (`RECEIPT_HOLD`)."""
    planned = await plan(cells, directory, org)
    owner = new_owner("run")
    if planned.move is None:
        record = await directory.call(
            "POST",
            "",
            {"org": org, "from_cell": cells.source.cell, "to_cell": settings.cell, "owner": owner},
        )
    else:
        record = await claim(cells, directory, planned.move, owner)
    move = cell_move_copy.Move(record["move_id"], owner["owner"], org)
    await mark_source(cells.source_pg, org, move.move_id, move.owner)
    await mark_target(cells.target_pg, org, move.move_id, move.owner, str(cells.source.cell))
    # The staging tables of the runs it replaced, whose statements the takeover ended.
    await _drop_staging(cells)
    if not await _recorded(cells.target_pg, move):
        await clear(cells, move)
    units = unrecorded = 0
    for pt in planned.pg_tables:
        units += await cell_move_copy.copy_pg_table(
            cells.source_pg, cells.target_pg, move, pt, fmt=planned.pg_format
        )
    for ct in planned.ch_tables:
        copied, left = await cell_move_copy.copy_ch_table(
            cells.source_ch, cells.target_ch, cells.target_pg, move, ct, threads=threads
        )
        units += copied
        unrecorded += left
    return {
        **planned.answer(org, str(cells.source.cell)),
        "move_id": move.move_id,
        "units": units,
        "unrecorded": unrecorded,
    }


async def _recorded(conn: Any, move: cell_move_copy.Move) -> bool:
    return bool(
        await conn.fetchval(
            "SELECT EXISTS (SELECT 1 FROM loom.cell_move_units WHERE org = $1 AND move_id = $2)",
            move.org,
            move.move_id,
        )
    )


async def clear(cells: Cells, move: cell_move_copy.Move) -> list[str]:
    """X's rows at C2 in every table a move clears, where a read finds one, and the unit
    records of any earlier move of X; the tables it found rows of X in. Reads C2 alone, so
    a column C1 has and C2 lacks stops no clear."""
    async with cells.target_pg.transaction():
        await cell_move_copy.as_move(cells.target_pg, move)
        await cells.target_pg.execute(
            "DELETE FROM loom.cell_move_units WHERE org = $1 AND move_id <> $2",
            move.org,
            move.move_id,
        )
    found = [
        n
        for n in inventory.cleared(inventory.POSTGRES)
        if await cell_move_copy.clear_pg(cells.target_pg, move, n)
    ]
    for name in inventory.cleared(inventory.CLICKHOUSE):
        table = await cell_move_copy.ch_target(cells.target_ch, name, cells.databases().target)
        if table is not None and await cell_move_copy.clear_ch(cells.target_ch, table, move.org):
            found.append(name)
    return found


async def _drop_staging(cells: Cells) -> list[str]:
    """Drop every staging table at C2; the ones it dropped."""
    databases = list(cells.databases().target.values())
    found = await cell_move_copy.staging_tables(cells.target_ch, databases)
    for physical in found:
        await cell_move_copy.drop_staging(cells.target_ch, physical)
    return found


async def _empty_target(cells: Cells, move: cell_move_copy.Move) -> None:
    """Delete X's rows and every staging table at C2, then read again until a sweep finds
    none: C2 holds nothing of X before the move lets its cells go. A replaced run whose
    statements the takeover ended may have sent one more before it learned of it."""
    found: list[str] = []
    for _ in range(SWEEPS):
        found = await _drop_staging(cells) + await clear(cells, move)
        if not found:
            return
    raise cell_move_copy.CopyFailed(
        f"this cell still holds rows of {move.org!r} in {', '.join(found)} after "
        f"{SWEEPS} sweeps: a replaced run still writes them; run abort again"
    )


async def status(target_pg: Any, directory: Directory, org: str) -> dict[str, Any]:
    found = (await directory.call("GET", f"?org={quote(org, safe='')}"))["moves"]
    units = await target_pg.fetch(
        "SELECT move_id, source_table, count(*) AS units, "
        "count(*) FILTER (WHERE fingerprint = 'forgotten') AS unrecorded "
        "FROM loom.cell_move_units WHERE org = $1 GROUP BY move_id, source_table "
        "ORDER BY move_id, source_table",
        org,
    )
    return {
        "org": org,
        "moves": found,
        "units": [dict(r) for r in units],
    }


async def abort(cells: Cells, directory: Directory, org: str) -> dict[str, Any]:
    """End X's open move: the router's record (C2's count of placed orgs given back), C2's
    copy, C2's row (`moved`, naming C1) and C1's mark, then the move's hold on both cells.
    Each step is one a second run repeats or finds done; a move whose cells are let go has
    ended, and a later run refuses it."""
    found = await directory.check(org, str(cells.source.cell), str(settings.cell))
    await _stores(cells, found)
    record = found["move"]
    if record is None:
        raise Refused(f"org {org!r} has no open move")
    if record["state"] not in ("open", "aborted"):
        raise Refused(f"move {record['move_id']} is {record['state']}; only an open one aborts")
    if (record["from_cell"], record["to_cell"]) != (cells.source.cell, settings.cell):
        raise Refused(f"move {record['move_id']} is not from the source cell to this one")
    owner = new_owner("abort")
    record = await claim(cells, directory, record, owner)
    move = cell_move_copy.Move(record["move_id"], owner["owner"], org)
    if record["state"] == "open":
        await directory.call("POST", f"/{move.move_id}/abort", {"owner": move.owner})
    # C2's row names the new owner before its copy is deleted in the move's own session.
    await _write_tenancy(
        cells.target_pg,
        "UPDATE loom.tenancy SET owner = $3, change_seq = $1 "
        "WHERE org = $2 AND move_id = $4 AND state IN ('incoming', 'moved')",
        org,
        move.owner,
        move.move_id,
    )
    await _empty_target(cells, move)
    async with cells.target_pg.transaction():
        await cell_move_copy.as_move(cells.target_pg, move)
        await cells.target_pg.execute(
            "DELETE FROM loom.cell_move_units WHERE org = $1 AND move_id = $2", org, move.move_id
        )
    await _write_tenancy(
        cells.target_pg,
        "UPDATE loom.tenancy SET state = 'moved', peer_cell = $3, state_at = now(), "
        "change_seq = $1 WHERE org = $2 AND move_id = $4",
        org,
        str(cells.source.cell),
        move.move_id,
    )
    await _write_tenancy(
        cells.source_pg,
        "UPDATE loom.tenancy SET move_id = NULL, owner = NULL, change_seq = $1, "
        "state_at = now() WHERE org = $2 AND move_id = $3 AND state = 'held'",
        org,
        move.move_id,
    )
    released = await directory.call("POST", f"/{move.move_id}/release", {"owner": move.owner})
    return {"org": org, "move_id": move.move_id, "state": released["state"]}


# --- Wiring -------------------------------------------------------------------------------


async def _opened(store: str, opening: Awaitable[Any]) -> Any:
    try:
        return await opening
    except Exception as e:  # noqa: BLE001 — a driver's text can name the env file's host
        raise StoreUnopened(f"{store} did not open ({type(e).__name__})") from None


async def _open_cells(source: Settings, target_ch: Any) -> Cells:
    """Both cells' stores; each one opened is closed again when a later one fails."""
    opened: list[Any] = []
    try:
        source_pg = await _opened(
            "the source cell's Postgres",
            pg.connect_dedicated(dsn=source.pg_dsn, extra_settings=cell_move_copy.TEXT_SETTINGS),
        )
        opened.append(source_pg)
        target_pg = await _opened(
            "this cell's Postgres",
            pg.connect_dedicated(extra_settings=cell_move_copy.TEXT_SETTINGS),
        )
        opened.append(target_pg)
        source_ch = ExternalCHClient(
            host=str(source.ch_host),
            port=int(source.ch_port),
            secure=bool(source.ch_secure),
            database=str(source.ch_database),
            username=str(source.ch_user),
            password=str(source.ch_password),
        )
        await _opened("the source cell's ClickHouse", source_ch.connect())
    except BaseException:
        for conn in opened:
            await conn.close()
        raise
    return Cells(source, source_pg, target_pg, source_ch, target_ch)


async def _close_cells(cells: Cells) -> None:
    for conn in (cells.source_pg, cells.target_pg):
        await conn.close()
    await cells.source_ch.disconnect()


def _run(
    args: argparse.Namespace,
    step: Callable[[Cells, Directory], Awaitable[dict[str, Any]]],
    *,
    statement_timeout: float = 0.0,
) -> int:
    """Run `step` on both cells' stores. `statement_timeout`, when given, is the deadline of
    each ClickHouse statement, the connect included."""
    name = f"loom cell move {args.move_cmd}"
    if reason := _args_problem(args.org, args.to):
        print(f"{name}: {reason}", file=sys.stderr)
        return 2
    router = cell_cli.operator_router(args)
    if isinstance(router, str):
        print(f"{name}: {router}", file=sys.stderr)
        return 2
    try:
        source = read_source(Path(args.source_env))
    except Exception as e:  # noqa: BLE001 — a settings file's error names no value
        print(f"{name}: {e}", file=sys.stderr)
        return 2

    async def run(client: Any) -> int:
        try:
            cells = await _open_cells(source, client)
        except StoreUnopened as e:
            print(f"{name}: stopped: {e}; run the same command again", file=sys.stderr)
            return 4
        try:
            result = await step(cells, Directory(router))
        except (Refused, cell_move_copy.NotCopyable) as e:
            print(f"{name}: refused: {e}", file=sys.stderr)
            return 2
        except cell_move_copy.CopyFailed as e:
            print(f"{name}: stopped: {e}", file=sys.stderr)
            return 5
        except asyncio.CancelledError:
            print(f"{name}: stopped; run the same command again", file=sys.stderr)
            raise
        except Exception as e:  # noqa: BLE001 — an unknown outcome names its retry
            # `error_line` leaves out the URL the driver appends: the source's address.
            print(
                f"{name}: stopped ({type(e).__name__}: {ch_errors.error_line(e)}); "
                "run the same command again",
                file=sys.stderr,
            )
            return 4
        finally:
            await _close_cells(cells)
        print(json.dumps(result, indent=2, sort_keys=True, default=str))
        return 0

    with ch.statement_timeout(statement_timeout):
        return run_connected(run, org_free=writes("copies an org's rows into this cell"))


def cmd_plan(args: argparse.Namespace) -> int:
    return _run(args, lambda cells, d: _planned(cells, d, args.org))


async def _planned(cells: Cells, directory: Directory, org: str) -> dict[str, Any]:
    return (await plan(cells, directory, org)).answer(org, str(cells.source.cell))


def cmd_precopy(args: argparse.Namespace) -> int:
    print(f"loom cell move precopy: refused: {RECEIPT_HOLD}", file=sys.stderr)
    return 2


def cmd_abort(args: argparse.Namespace) -> int:
    if args.statement_timeout <= 0:
        print(
            "loom cell move abort: --statement-timeout is a positive number of seconds",
            file=sys.stderr,
        )
        return 2
    # Each ClickHouse statement of an abort may delete one whole partition of X's rows.
    return _run(
        args,
        lambda cells, d: abort(cells, d, args.org),
        statement_timeout=args.statement_timeout,
    )


def cmd_status(args: argparse.Namespace) -> int:
    name = "loom cell move status"
    if reason := _args_problem(args.org):
        print(f"{name}: {reason}", file=sys.stderr)
        return 2
    router = cell_cli.operator_router(args)
    if isinstance(router, str):
        print(f"{name}: {router}", file=sys.stderr)
        return 2

    async def run(_client: Any) -> int:
        conn = await pg.connect_dedicated()
        try:
            result = await status(conn, Directory(router), args.org)
        except Exception as e:  # noqa: BLE001 — a read names its failure
            print(f"{name}: {type(e).__name__}: {e}", file=sys.stderr)
            return 4
        finally:
            await conn.close()
        print(json.dumps(result, indent=2, sort_keys=True, default=str))
        return 0

    return run_connected(run, org_free=reads("reads an org's moves and copied units"))


def add_move_parser(csub: Any) -> None:
    p = csub.add_parser("move", help="Move an org's rows from another cell into this one.")
    msub = p.add_subparsers(dest="move_cmd", required=True)
    commands = (
        ("plan", cmd_plan, "Check what moving the org needs; change nothing."),
        ("precopy", cmd_precopy, "Copy the org's rows; refused in this build."),
        ("abort", cmd_abort, "End the org's open move and delete its copy here."),
        ("status", cmd_status, "Print the org's moves and this cell's copied units."),
    )
    for name, func, help_text in commands:
        c = msub.add_parser(name, help=help_text)
        c.add_argument("--org", required=True, help="The org to move")
        if name != "status":
            c.add_argument("--to", required=True, help="This cell's name (LOOM_CELL)")
            c.add_argument(
                "--source-env",
                required=True,
                help="The env file of the cell that holds the org (the user's own, mode 0600)",
            )
        if name == "abort":
            c.add_argument(
                "--statement-timeout",
                type=float,
                default=3600.0,
                help="The deadline in seconds of each ClickHouse statement, which may delete "
                "one whole partition of the org's rows (default 3600)",
            )
        c.add_argument("--router", help="The router's URL (default: LOOM_CELL_ROUTER_URL)")
        c.set_defaults(func=func)

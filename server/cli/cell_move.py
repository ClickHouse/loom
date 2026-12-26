"""`loom cell move plan|precopy|status|abort`: move an org's rows from the cell that holds
it (C1) to another cell (C2) ahead of the flip (docs/architecture/cells.md, "Moving an
org"). Each command runs with C2's own configuration; `--source-env` names C1's env
file, read for its stores alone and printed nowhere.

- `plan` checks what a move needs and changes nothing.
- `precopy` opens the move at the router, or takes it over from an earlier run, marks
  both cells' tenancy rows with it (C1 `held`, C2 `incoming`), empties X at C2 on the
  move's first pass and copies every unit of every table this build copies.
- `status` prints the router's record of X's moves and C2's recorded units.
- `abort` ends an open move: the router's record, C2's copy and both tenancy rows.

Exit codes: 0 done; 2 refused, naming what clears it (a refusal of `plan`'s checks changes
nothing); 4 the outcome is unknown: run the same command again; 5 a unit failed its
verification, named.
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
from urllib.parse import quote

import httpx
from pydantic import ValidationError

from server.cli import cell as cell_cli
from server.cli import cell_each_state
from server.cli import cell_move_copy as copy
from server.cli import cell_move_inventory as inventory
from server.cli._ch import reads, run_connected, writes
from server.cli.cell_update_config import GivenSettings
from server.core import (
    cell,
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


class Refused(Exception):
    """A move cannot start or go on as asked; nothing was changed (exit 2)."""


@dataclass
class Cells:
    """Both cells' stores, open for one command."""

    source: Settings
    source_pg: Any
    target_pg: Any
    source_ch: Any
    target_ch: Any

    def databases(self) -> tuple[dict[str, str], dict[str, str]]:
        return (
            {
                ch_names.SCHEMA: str(self.source.ch_database),
                ch_names.TELEMETRY: str(self.source.ch_telemetry_database),
            },
            {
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
        if answer.status_code == 409 or answer.status_code == 404:
            raise Refused(f"the router refused ({answer.status_code}): {said['error']}")
        if answer.status_code != 200:
            raise RuntimeError(f"the router answered {answer.status_code}: {said['error']}")
        return said

    async def unfinished(self, org: str) -> dict[str, Any] | None:
        found = await self.call("GET", f"?org={quote(org, safe='')}&unfinished=1")
        return found["moves"][0] if found["moves"] else None

    async def aborted(self, org: str) -> dict[str, Any] | None:
        """X's latest move, when it was aborted and still holds its cells."""
        found = (await self.call("GET", f"?org={quote(org, safe='')}"))["moves"]
        last = max(found, key=lambda m: m["opened_at"], default=None)
        return last if last is not None and last["state"] == "aborted" else None


def new_owner(kind: str) -> dict[str, str]:
    """A run's owner record: a fresh id, its kind, and the process tag its Postgres
    sessions carry as `application_name`, which a takeover ends them by."""
    tag = provider_process.participant_tag(provider_process.process_identity())
    return {"owner": secrets.token_hex(16), "kind": kind, "process": tag}


async def claim(
    cells: Cells, directory: Directory, move: dict[str, Any], owner: dict[str, str]
) -> Any:
    """Take `move` over for `owner`, end the Postgres sessions of every owner it replaced
    on both cells, and tell the router they were waited for."""
    move_id = move["move_id"]
    taken = await directory.call(
        "POST", f"/{move_id}/owner", {"expected_owner": move["owner"], "owner": owner}
    )
    if not taken["unwaited"]:
        return taken
    for gone in taken["unwaited"]:
        process = taken["owners"].get(gone, {}).get("process", "")
        for conn in (cells.source_pg, cells.target_pg):
            if process:
                await end_sessions(conn, process)
    return await directory.call(
        "POST", f"/{move_id}/waited", {"owner": owner["owner"], "handled": taken["unwaited"]}
    )


# --- Checks -------------------------------------------------------------------------------


def _args_problem(args: argparse.Namespace) -> str:
    if cell.named_org(args.org) is None:
        return "--org names a nonempty Postgres org"
    if not settings.cell:
        return "run it with the target cell's own configuration (LOOM_CELL set)"
    if getattr(args, "to", settings.cell) != settings.cell:
        return f"run it with the target cell's configuration: set LOOM_CELL={args.to}"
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


async def _versions(cells: Cells) -> dict[str, Any]:
    """The two cells' Postgres majors and ClickHouse versions, refused when C2 runs an
    older Postgres major or another ClickHouse version, or a live process of either cell
    runs a build that does not read a move's states."""
    majors = [await copy.pg_major(c) for c in (cells.source_pg, cells.target_pg)]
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
    """C1 holds X, and C2 holds it nowhere but as this move's (or an earlier move's) copy."""
    source = await cells.source_pg.fetchrow(_TENANCY, org)
    if source is None or source["state"] != org_move.HELD:
        raise Refused(f"the source cell does not hold org {org!r} as `held`")
    if source["move_id"] not in (None, move_id):
        raise Refused(f"the source cell's row of {org!r} names move {source['move_id']}")
    target = await cells.target_pg.fetchrow(_TENANCY, org)
    if target is not None and target["state"] not in ("moved", "incoming"):
        raise Refused(f"this cell holds org {org!r} as {target['state']!r}")


async def _has_rows(cells: Cells, org: str, store: str, name: str) -> bool:
    if store == "postgres":
        return bool(
            await cells.source_pg.fetchval(
                f"SELECT EXISTS (SELECT 1 FROM loom.{name} WHERE org = $1)", org
            )
        )
    alias, table = name.split(".", 1)
    physical = f"{ch_names.quote(cells.databases()[0][alias])}.{ch_names.quote(table)}"
    row = await cells.source_ch.query_one(
        f"SELECT count() AS n FROM (SELECT 1 FROM {physical} WHERE org = {{org:String}} LIMIT 1)",
        {"org": org},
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


async def _tables(cells: Cells) -> tuple[list[copy.PgTable], list[copy.ChTable]]:
    """Every table precopy copies, as both cells store it."""
    pg_tables = []
    for name in inventory.copied_now(inventory.POSTGRES, inventory.PRECOPIED):
        children = sorted(c for c, t in inventory.POSTGRES.items() if t.parent == name)
        pg_tables.append(await copy.pg_table(cells.source_pg, cells.target_pg, name, children))
    ch_tables = []
    for name in inventory.copied_now(inventory.CLICKHOUSE, inventory.PRECOPIED):
        staged = inventory.CLICKHOUSE[name].rule == inventory.STAGED
        ch_tables.append(
            await copy.ch_table(
                cells.source_ch, cells.target_ch, name, cells.databases(), staged=staged
            )
        )
    return pg_tables, ch_tables


async def plan(cells: Cells, org: str, move_id: str = "") -> dict[str, Any]:
    """Every check a move makes before it changes anything; `Refused` names the first."""
    versions = await _versions(cells)
    await _holds(cells, org, move_id)
    if blockers := await _blockers(cells, org):
        raise Refused("; ".join(blockers))
    try:
        pg_tables, ch_tables = await _tables(cells)
    except copy.NotCopyable as e:
        raise Refused(str(e)) from None
    return {
        **versions,
        "org": org,
        "from_cell": cells.source.cell,
        "to_cell": settings.cell,
        "postgres_tables": len(pg_tables),
        "clickhouse_tables": len(ch_tables),
    }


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


# --- Commands -----------------------------------------------------------------------------


async def precopy(cells: Cells, directory: Directory, org: str) -> dict[str, Any]:
    owner = new_owner("run")
    found = await directory.unfinished(org)
    if found is not None and (found["from_cell"], found["to_cell"]) != (
        cells.source.cell,
        settings.cell,
    ):
        raise Refused(f"move {found['move_id']} of {org!r} goes elsewhere; abort it first")
    if found is not None and found["state"] != "open":
        raise Refused(f"move {found['move_id']} is {found['state']}; precopy runs before apply")
    checked = await plan(cells, org, found["move_id"] if found else "")
    if found is None:
        move = await directory.call(
            "POST",
            "",
            {"org": org, "from_cell": cells.source.cell, "to_cell": settings.cell, "owner": owner},
        )
    else:
        move = await claim(cells, directory, found, owner)
    the = copy.Move(move["move_id"], owner["owner"], org)
    await mark_source(cells.source_pg, org, the.move_id, the.owner)
    await mark_target(cells.target_pg, org, the.move_id, the.owner, str(cells.source.cell))
    pg_tables, ch_tables = await _tables(cells)
    if not await _recorded(cells.target_pg, the):
        await clear(cells, the, ch_tables)
    fmt = checked["pg_format"]
    units = 0
    for pt in pg_tables:
        for namespace in await copy.pg_units(cells.source_pg, pt, org):
            await copy.copy_pg_unit(cells.source_pg, cells.target_pg, the, pt, namespace, fmt=fmt)
            units += 1
    for ct in ch_tables:
        for p in await copy.ch_units(cells.source_ch, ct, org):
            await copy.copy_ch_unit(cells.source_ch, cells.target_ch, cells.target_pg, the, ct, p)
            units += 1
        await copy.drop_staging(cells.target_ch, ct)
    return {**checked, "move_id": the.move_id, "owner": the.owner, "units": units}


async def _recorded(conn: Any, move: copy.Move) -> bool:
    return bool(
        await conn.fetchval(
            "SELECT EXISTS (SELECT 1 FROM loom.cell_move_units WHERE org = $1 AND move_id = $2)",
            move.org,
            move.move_id,
        )
    )


async def clear(cells: Cells, move: copy.Move, ch_tables: list[copy.ChTable]) -> None:
    """The first pass: X's rows at C2 in every table a move copies, and the unit records of
    any earlier move of X, before any unit of this one is recorded."""
    async with cells.target_pg.transaction():
        await copy.as_move(cells.target_pg, move)
        await cells.target_pg.execute(
            "DELETE FROM loom.cell_move_units WHERE org = $1 AND move_id <> $2",
            move.org,
            move.move_id,
        )
    for name in inventory.cleared(inventory.POSTGRES):
        await copy.clear_pg(cells.target_pg, move, name)
    copied = {t.name: t for t in ch_tables}
    for name in inventory.cleared(inventory.CLICKHOUSE):
        table = copied.get(name)
        if table is None:
            table = await copy.ch_table(
                cells.source_ch,
                cells.target_ch,
                name,
                cells.databases(),
                staged=False,
            )
        await copy.clear_ch(cells.target_ch, table, move.org)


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
    Each step is one a second run repeats or finds done."""
    found = await directory.unfinished(org) or await directory.aborted(org)
    if found is None:
        raise Refused(f"org {org!r} has no open move")
    if found["state"] not in ("open", "aborted"):
        raise Refused(f"move {found['move_id']} is {found['state']}; only an open one aborts")
    if (found["from_cell"], found["to_cell"]) != (cells.source.cell, settings.cell):
        raise Refused(f"move {found['move_id']} is not from the source cell to this one")
    owner = new_owner("abort")
    move = await claim(cells, directory, found, owner)
    the = copy.Move(move["move_id"], owner["owner"], org)
    if move["state"] == "open":
        move = await directory.call("POST", f"/{the.move_id}/abort", {"owner": the.owner})
    # C2's row names the new owner before its copy is deleted in the move's own session.
    await _write_tenancy(
        cells.target_pg,
        "UPDATE loom.tenancy SET owner = $3, change_seq = $1 "
        "WHERE org = $2 AND move_id = $4 AND state IN ('incoming', 'moved')",
        org,
        the.owner,
        the.move_id,
    )
    _, ch_tables = await _tables(cells)
    await clear(cells, the, ch_tables)
    async with cells.target_pg.transaction():
        await copy.as_move(cells.target_pg, the)
        await cells.target_pg.execute(
            "DELETE FROM loom.cell_move_units WHERE org = $1 AND move_id = $2", org, the.move_id
        )
    await _write_tenancy(
        cells.target_pg,
        "UPDATE loom.tenancy SET state = 'moved', peer_cell = $3, state_at = now(), "
        "change_seq = $1 WHERE org = $2 AND move_id = $4",
        org,
        str(cells.source.cell),
        the.move_id,
    )
    await _write_tenancy(
        cells.source_pg,
        "UPDATE loom.tenancy SET move_id = NULL, owner = NULL, change_seq = $1, "
        "state_at = now() WHERE org = $2 AND move_id = $3 AND state = 'held'",
        org,
        the.move_id,
    )
    move = await directory.call("POST", f"/{the.move_id}/release", {"owner": the.owner})
    return {"org": org, "move_id": the.move_id, "state": move["state"]}


# --- Wiring -------------------------------------------------------------------------------


async def _open_cells(source: Settings, target_ch: Any) -> Cells:
    source_pg = await pg.connect_dedicated(dsn=source.pg_dsn, extra_settings=copy.TEXT_SETTINGS)
    try:
        target_pg = await pg.connect_dedicated(extra_settings=copy.TEXT_SETTINGS)
    except BaseException:
        await source_pg.close()
        raise
    source_ch = ExternalCHClient(
        host=str(source.ch_host),
        port=int(source.ch_port),
        secure=bool(source.ch_secure),
        database=str(source.ch_database),
        username=str(source.ch_user),
        password=str(source.ch_password),
    )
    await source_ch.connect()
    return Cells(source, source_pg, target_pg, source_ch, target_ch)


async def _close_cells(cells: Cells) -> None:
    for conn in (cells.source_pg, cells.target_pg):
        await conn.close()
    await cells.source_ch.disconnect()


def _run(
    args: argparse.Namespace,
    step: Callable[[Cells, Directory], Awaitable[dict[str, Any]]],
) -> int:
    name = f"loom cell move {args.move_cmd}"
    if reason := _args_problem(args):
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

    async def run(ch: Any) -> int:
        cells = await _open_cells(source, ch)
        try:
            result = await step(cells, Directory(router))
        except Refused as e:
            print(f"{name}: refused: {e}", file=sys.stderr)
            return 2
        except copy.CopyFailed as e:
            print(f"{name}: stopped: {e}", file=sys.stderr)
            return 5
        except asyncio.CancelledError:
            print(f"{name}: stopped; run the same command again", file=sys.stderr)
            raise
        except Exception as e:  # noqa: BLE001 — an unknown outcome names its retry
            print(
                f"{name}: stopped ({type(e).__name__}: {e}); run the same command again",
                file=sys.stderr,
            )
            return 4
        finally:
            await _close_cells(cells)
        print(json.dumps(result, indent=2, sort_keys=True, default=str))
        return 0

    return run_connected(run, org_free=writes("copies an org's rows into this cell"))


def cmd_plan(args: argparse.Namespace) -> int:
    return _run(args, lambda cells, _d: plan(cells, args.org))


def cmd_precopy(args: argparse.Namespace) -> int:
    return _run(args, lambda cells, d: precopy(cells, d, args.org))


def cmd_abort(args: argparse.Namespace) -> int:
    return _run(args, lambda cells, d: abort(cells, d, args.org))


def cmd_status(args: argparse.Namespace) -> int:
    name = "loom cell move status"
    if reason := _args_problem(args):
        print(f"{name}: {reason}", file=sys.stderr)
        return 2
    router = cell_cli.operator_router(args)
    if isinstance(router, str):
        print(f"{name}: {router}", file=sys.stderr)
        return 2

    async def run(_ch: Any) -> int:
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
        ("precopy", cmd_precopy, "Open or take over the move and copy the org's rows."),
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
        c.add_argument("--router", help="The router's URL (default: LOOM_CELL_ROUTER_URL)")
        c.set_defaults(func=func)

"""`loom cell move plan|precopy|apply|status|abort|backed-up|remove|recover`: move an org
from the cell that holds it (C1) to another cell (C2) (docs/architecture/cells.md, "Moving
an org"). Each command runs with C2's own configuration; `--source-env` names C1's env
file, read for its stores alone and printed nowhere.

- `plan` checks what a move needs and changes nothing.
- `precopy` opens the move at the router, or takes it over from an earlier run, writes its
  owner on both cells' tenancy rows (C1 `held`, C2 `incoming`), empties X at C2 on the
  move's first pass and copies every unit of every table this build copies.
- `apply` fences X at C1, copies what changed and flips it to C2
  (server/cli/cell_move_apply.py).
- `status` prints the router's record of X's moves and C2's recorded units.
- `abort` ends an open or flipping move: the router's record, C2's copy and both tenancy
  rows.
- `backed-up` records C2's backups once the move flipped, and `remove` then empties C1 of
  X and ends the move (server/cli/cell_move_remove.py).
- `recover` ends a move a restore of either cell stopped (server/cli/cell_move_recover.py).

Exit codes: 0 done; 2 refused, naming what clears it (a refusal of `plan`'s checks changes
nothing); 3 `apply` lifted its window, C1 serving X again: run it again; 4 the outcome is
unknown: run the same command again; 5 a unit failed its verification, or something an
operator settles holds `apply`, named.
"""

from __future__ import annotations

import argparse
import asyncio
import io
import json
import secrets
import sys
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, replace
from datetime import datetime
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
    pg_mirrors,
    provider_process,
    star_patterns,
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


class Lifted(Exception):
    """`apply` lifted its window before the flip: the source serves the org again, the
    target keeps its verified units (exit 3)."""


class Blocked(Exception):
    """Something an operator settles holds the move, named (exit 5)."""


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

    async def latest(self, org: str) -> dict[str, Any] | None:
        """X's latest move, in any state."""
        found = (await self.call("GET", f"?org={quote(org, safe='')}"))["moves"]
        return max(found, key=lambda m: m["opened_at"], default=None)

    async def cell(self, name: str) -> dict[str, Any]:
        """A cell's directory row, as `loom cell` reads it."""
        from server.cli import cell_control

        return await cell_control.request(self._router, name, None, "", method="GET")

    async def aborted(self, org: str) -> dict[str, Any] | None:
        """X's latest move, when it was aborted and still holds its cells."""
        last = await self.latest(org)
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


async def check_versions(cells: Cells) -> dict[str, Any]:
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
    await check_readers(cells)
    return {"pg_format": "binary" if majors[0] == majors[1] else "text", "majors": majors}


async def check_readers(cells: Cells) -> None:
    """Refused while a live process of either cell runs a build that does not read a
    move's states."""
    for name, conn in ((cells.source.cell, cells.source_pg), (settings.cell, cells.target_pg)):
        _, behind = await pg_instances.below(
            org_move.READER_MIGRATION, live_s=instances.live_window_s(), conn=conn
        )
        if behind:
            raise Refused(
                f"a live process of cell {name} runs a build before migration "
                f"{org_move.READER_MIGRATION}, which reads a move's states; upgrade it first"
            )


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


async def has_rows(cells: Cells, org: str, store: str, name: str) -> bool:
    """Whether C1 holds a row of `org` in `name` (`loom.x` in ClickHouse)."""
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


async def blockers(cells: Cells, org: str) -> list[str]:
    """X's rows in a table a move refuses, or whose copy rule this build lacks."""
    found = []
    for store, tables in (("postgres", inventory.POSTGRES), ("clickhouse", inventory.CLICKHOUSE)):
        waits = inventory.waiting(tables, inventory.COPIED)
        refused = {n for n, t in tables.items() if t.klass == "refused"}
        for name in sorted(waits.keys() | refused):
            if tables[name].finder != inventory.BY_ORG:
                continue
            if await has_rows(cells, org, store, name):
                why = f"waits on the {waits[name]} rule" if name in waits else "stops a move"
                found.append(f"{store} {name}: holds rows of {org!r} and {why}")
    return found


async def tables(
    cells: Cells, klasses: frozenset[str] = inventory.PRECOPIED
) -> tuple[list[copy.PgTable], list[copy.ChTable]]:
    """Every table of `klasses` this build copies (precopy's by default), as both cells
    store it."""
    pg_tables = []
    for name in inventory.copied_now(inventory.POSTGRES, klasses):
        children = sorted(c for c, t in inventory.POSTGRES.items() if t.parent == name)
        pg_tables.append(await copy.pg_table(cells.source_pg, cells.target_pg, name, children))
    ch_tables = []
    for name in inventory.copied_now(inventory.CLICKHOUSE, klasses):
        staged = inventory.CLICKHOUSE[name].rule == inventory.STAGED
        ch_tables.append(
            await copy.ch_table(
                cells.source_ch, cells.target_ch, name, cells.databases(), staged=staged
            )
        )
    return pg_tables, ch_tables


def _names(row: dict[str, Any], org: str) -> bool:
    """Whether a cell's directory row lists `org` among the configured orgs of its current
    or next fingerprint."""
    return any(
        org in ((row.get(name) or {}).get("fields") or {}).get("configured_orgs", [])
        for name in ("current_fp", "next_fp")
    )


async def configured_step(directory: Directory, cells: Cells, org: str) -> str:
    """The step a move of a configured org needs before its drain: '' when the source's
    configuration does not name it. The first cell keeps its configured orgs (refused); a
    later cell drops the org with `loom cell update` first, since after the flip its later
    updates would refuse an org placed in another cell."""
    source = str(cells.source.cell)
    row = await directory.cell(source)
    if not _names(row, org):
        return ""
    if row.get("is_first"):
        raise Refused(f"org {org!r} is a configured org of the first cell, which keeps it")
    return (
        f"run `loom cell update --cell {source} --config` with a configuration that does not "
        f"name org {org!r}, then `--finish`, before `apply`; name it in this cell's "
        "configuration once the move flipped"
    )


def issuer_refusal(source: Settings, org: str) -> str:
    """Why the org's end-user tokens would not be served here after the flip: they go by
    their `org` claim to the org's cell, so each end-user issuer the source trusts for the
    org must be this cell's too, with the same keys and an `orgs` entry that matches it."""
    ours = settings.end_user_issuers()
    for issuer, theirs in sorted(source.end_user_issuers().items()):
        if not any(star_patterns.matches(p, org) for p in theirs.orgs):
            continue
        mine = ours.get(issuer)
        if mine is None or replace(mine, orgs=theirs.orgs) != theirs:
            return (
                f"end-user issuer {issuer!r} signs for org {org!r} at the source with an "
                "entry this cell's LOOM_JWT_END_USER_ISSUERS_JSON lacks: give this cell "
                "the source's entry for it"
            )
        if not any(star_patterns.matches(p, org) for p in mine.orgs):
            return (
                f"end-user issuer {issuer!r} signs for org {org!r} at the source, and this "
                "cell's LOOM_JWT_END_USER_ISSUERS_JSON entry for it matches no such org"
            )
    return ""


async def plan(cells: Cells, directory: Directory, org: str, move_id: str = "") -> dict[str, Any]:
    """Every check a move makes before it changes anything; `Refused` names the first."""
    versions = await check_versions(cells)
    await _holds(cells, org, move_id)
    if reason := issuer_refusal(cells.source, org):
        raise Refused(reason)
    needs = await configured_step(directory, cells, org)
    if found := await blockers(cells, org):
        raise Refused("; ".join(found))
    try:
        pg_tables, ch_tables = await tables(cells)
    except copy.NotCopyable as e:
        raise Refused(str(e)) from None
    return {
        **versions,
        "org": org,
        "from_cell": cells.source.cell,
        "to_cell": settings.cell,
        "postgres_tables": len(pg_tables),
        "clickhouse_tables": len(ch_tables),
        **({"before_apply": needs} if needs else {}),
    }


# --- Tenancy rows -------------------------------------------------------------------------


async def _write_tenancy(conn: Any, sql: str, *args: Any) -> str:
    """One write of a tenancy row, under the writer contract of `loom.orgs`: the seq lock,
    then a fresh `change_seq` ($1 of `sql`)."""
    async with conn.transaction():
        await conn.execute("SELECT pg_advisory_xact_lock($1)", org_registry.ORGS_SEQ_LOCK)
        seq = await conn.fetchval("SELECT nextval('loom.orgs_change_seq')")
        return str(await conn.execute(sql, seq, *args))


def run_owners(move: dict[str, Any]) -> list[str]:
    """Every run's owner the move's record lists: the only owners a run takes a tenancy row
    from. An abort writes its owner on the rows before the router lists it, so a row whose
    owner the record does not list as a run's is an abort's."""
    return sorted(o for o, held in move["owners"].items() if held.get("kind") == "run")


async def own_rows(cells: Cells, the: copy.Move, move: dict[str, Any]) -> None:
    """Write the run's owner on both cells' rows of the org, C1's first: C1's row takes the
    move where it names none yet, C2's becomes `incoming` where it is a row an earlier move
    left `moved`, or none. A row an abort holds refuses (exit 2), as does one of another
    move; C2's row `held` under the move (the flip committed) is left as it is."""
    runs = run_owners(move)
    status = await _write_tenancy(
        cells.source_pg,
        "UPDATE loom.tenancy SET move_id = $3, owner = $4, change_seq = $1, state_at = now() "
        "WHERE org = $2 AND ((state = 'held' AND move_id IS NULL) "
        "OR (move_id = $3 AND owner = ANY($5::text[])))",
        the.org,
        the.move_id,
        the.owner,
        runs,
    )
    if status != "UPDATE 1":
        raise Refused(
            f"the source cell's row of {the.org!r} names another move or an abort: run "
            "`plan`, or `abort` to finish an abort"
        )
    found = await cells.target_pg.fetchrow(_TENANCY, the.org)
    if found is not None and found["state"] == org_move.HELD and found["move_id"] == the.move_id:
        return
    status = await _write_tenancy(
        cells.target_pg,
        "INSERT INTO loom.tenancy AS t (org, state, move_id, owner, peer_cell, state_at, "
        "change_seq) VALUES ($2, 'incoming', $3, $4, $5, now(), $1) "
        "ON CONFLICT (org) DO UPDATE SET state = 'incoming', move_id = $3, owner = $4, "
        "peer_cell = $5, peer_host = NULL, state_at = now(), change_seq = $1 "
        "WHERE t.state = 'moved' OR (t.state = 'incoming' AND t.move_id = $3 "
        "AND t.owner = ANY($6::text[]))",
        the.org,
        the.move_id,
        the.owner,
        str(cells.source.cell),
        runs,
    )
    if status != "INSERT 0 1":
        raise Refused(
            f"this cell's row of {the.org!r} is another move's or an abort's: run `plan`, "
            "or `abort` to finish an abort"
        )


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
    checked = await plan(cells, directory, org, found["move_id"] if found else "")
    if found is None:
        move = await directory.call(
            "POST",
            "",
            {"org": org, "from_cell": cells.source.cell, "to_cell": settings.cell, "owner": owner},
        )
    else:
        move = await claim(cells, directory, found, owner)
    the = copy.Move(move["move_id"], owner["owner"], org)
    await own_rows(cells, the, move)
    pg_tables, ch_tables = await tables(cells)
    units = await copy_all(cells, the, pg_tables, ch_tables, checked["pg_format"])
    return {**checked, "move_id": the.move_id, "owner": the.owner, "units": units}


async def copy_all(
    cells: Cells,
    the: copy.Move,
    pg_tables: list[copy.PgTable],
    ch_tables: list[copy.ChTable],
    fmt: str,
) -> int:
    """Copy every unit of the org in `pg_tables` and `ch_tables` from C1, after the first
    pass's clear of C2 when C2 records no unit of the move; the units copied."""
    org = the.org
    if not await _recorded(cells.target_pg, the):
        await clear(cells, the, ch_tables)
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
    return units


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
    """End X's open or flipping move: C2's row taken first, so a flip that has not
    committed there never will, then C1's and the router's; the router's record (C2's
    count of placed orgs given back), C2's copy, C2's row (`moved`, naming C1), C1's
    constraints and its row `held` with no move, then the move's hold on both cells. Each
    step is one a second run repeats or finds done."""
    found = await directory.unfinished(org) or await directory.aborted(org)
    if found is None:
        raise Refused(f"org {org!r} has no open move")
    if found["state"] not in ("open", "flipping", "aborted"):
        raise Refused(
            f"move {found['move_id']} is {found['state']}; it flipped, and ends by removal"
        )
    if (found["from_cell"], found["to_cell"]) != (cells.source.cell, settings.cell):
        raise Refused(f"move {found['move_id']} is not from the source cell to this one")
    return await end_before_flip(cells, directory, found, new_owner("abort"))


async def end_before_flip(
    cells: Cells, directory: Directory, found: dict[str, Any], owner: dict[str, str]
) -> dict[str, Any]:
    """`abort`'s steps under `owner`, an abort's or a `recover`'s that already took the
    move over. C2's row may also read `sealed`: a restore of C2 sealed it."""
    from server.cli import cell_move_fence as fence

    org, move_id = found["org"], found["move_id"]
    the = copy.Move(move_id, owner["owner"], org)
    # A run's flip at C2 compares its own owner, so from this commit it cannot flip; the
    # read after it sees a flip that committed first.
    await _write_tenancy(
        cells.target_pg,
        "UPDATE loom.tenancy SET owner = $3, change_seq = $1 "
        "WHERE org = $2 AND move_id = $4 AND state IN ('incoming', 'moved', 'sealed')",
        org,
        the.owner,
        move_id,
    )
    target = await cells.target_pg.fetchrow(_TENANCY, org)
    if target is not None and target["move_id"] == move_id and target["state"] == org_move.HELD:
        raise Refused(
            f"this cell serves {org!r} under move {move_id}: the flip committed, so "
            "`loom cell move apply` finishes it"
        )
    await _write_tenancy(
        cells.source_pg,
        "UPDATE loom.tenancy SET owner = $3, change_seq = $1 WHERE org = $2 AND move_id = $4",
        org,
        the.owner,
        move_id,
    )
    move = await claim(cells, directory, found, owner)
    if move["state"] in ("open", "flipping"):
        move = await directory.call("POST", f"/{the.move_id}/abort", {"owner": the.owner})
    _, ch_tables = await tables(cells)
    await clear(cells, the, ch_tables)
    async with cells.target_pg.transaction():
        await copy.as_move(cells.target_pg, the)
        await cells.target_pg.execute(
            "DELETE FROM loom.cell_move_units WHERE org = $1 AND move_id = $2", org, the.move_id
        )
        # The registry row the flip wrote here (`apply`'s 9a); C2's row refuses X anyway.
        await cells.target_pg.execute("DELETE FROM loom.orgs WHERE org = $1", org)
    await _write_tenancy(
        cells.target_pg,
        "UPDATE loom.tenancy SET state = 'moved', peer_cell = $3, state_at = now(), "
        "change_seq = $1 WHERE org = $2 AND move_id = $4 "
        "AND state IN ('incoming', 'moved', 'sealed')",
        org,
        str(cells.source.cell),
        the.move_id,
    )
    c1 = await fence.side(cells.source_ch, str(cells.source.ch_cluster or ""))
    await fence.drop(c1, cells.databases()[0].values(), the.move_id, 300.0)
    await _write_tenancy(
        cells.source_pg,
        "UPDATE loom.tenancy SET state = 'held', move_id = NULL, owner = NULL, "
        "change_seq = $1, state_at = now() WHERE org = $2 AND move_id = $3 "
        "AND state IN ('held', 'draining', 'moving', 'sealed')",
        org,
        the.move_id,
    )
    async with cells.source_pg.transaction():
        for table in ("cell_move_dirty", "cell_move_claimed"):
            await cells.source_pg.execute(
                f"DELETE FROM loom.{table} WHERE move_id = $1", the.move_id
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
            # Every security mirror read the move makes, at either cell, covers its org.
            with pg_mirrors.reading(pg_mirrors.orgs([args.org])):
                result = await step(cells, Directory(router))
        except Refused as e:
            print(f"{name}: refused: {e}", file=sys.stderr)
            return 2
        except Lifted as e:
            print(f"{name}: lifted: {e}; run it again", file=sys.stderr)
            return 3
        except (copy.CopyFailed, Blocked) as e:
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
    return _run(args, lambda cells, d: plan(cells, d, args.org))


def cmd_precopy(args: argparse.Namespace) -> int:
    return _run(args, lambda cells, d: precopy(cells, d, args.org))


def cmd_apply(args: argparse.Namespace) -> int:
    from server.cli import cell_move_apply

    limits = cell_move_apply.Limits(
        max_window=args.max_window, drain_timeout=args.drain_timeout, wait=args.wait
    )
    return _run(args, lambda cells, d: cell_move_apply.apply(cells, d, args.org, limits))


def cmd_abort(args: argparse.Namespace) -> int:
    return _run(args, lambda cells, d: abort(cells, d, args.org))


def cmd_remove(args: argparse.Namespace) -> int:
    from server.cli import cell_move_remove

    return _run(args, lambda cells, d: cell_move_remove.remove(cells, d, args.org))


def cmd_recover(args: argparse.Namespace) -> int:
    from server.cli import cell_move_recover

    return _run(args, lambda cells, d: cell_move_recover.recover(cells, d, args.org))


def _router_only(
    args: argparse.Namespace,
    name: str,
    step: Callable[[Directory], Awaitable[dict[str, Any]]],
    declared: Any,
) -> int:
    """A command that reads or writes the router's record alone, with C2's configuration."""
    if reason := _args_problem(args):
        print(f"{name}: {reason}", file=sys.stderr)
        return 2
    router = cell_cli.operator_router(args)
    if isinstance(router, str):
        print(f"{name}: {router}", file=sys.stderr)
        return 2

    async def run(_ch: Any) -> int:
        try:
            result = await step(Directory(router))
        except Refused as e:
            print(f"{name}: refused: {e}", file=sys.stderr)
            return 2
        except Exception as e:  # noqa: BLE001 — an unknown outcome names its retry
            print(f"{name}: {type(e).__name__}: {e}; run the same command again", file=sys.stderr)
            return 4
        print(json.dumps(result, indent=2, sort_keys=True, default=str))
        return 0

    return run_connected(run, org_free=declared)


def cmd_backed_up(args: argparse.Namespace) -> int:
    from server.cli import cell_move_remove

    return _router_only(
        args,
        "loom cell move backed-up",
        lambda d: cell_move_remove.backed_up(
            d, args.org, args.postgres_start, args.postgres_backup, args.clickhouse_start
        ),
        writes("records this cell's backups on an org's move"),
    )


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
        ("apply", cmd_apply, "Fence the org at its cell, copy what changed and flip it here."),
        ("abort", cmd_abort, "End the org's open or flipping move and delete its copy here."),
        ("status", cmd_status, "Print the org's moves and this cell's copied units."),
        ("backed-up", cmd_backed_up, "Record this cell's backups once the org flipped here."),
        ("remove", cmd_remove, "Delete the org's copy at its earlier cell and end the move."),
        ("recover", cmd_recover, "End the org's move after a restore of either cell."),
    )
    for name, func, help_text in commands:
        c = msub.add_parser(name, help=help_text)
        c.add_argument("--org", required=True, help="The org to move")
        if name != "status":
            c.add_argument("--to", required=True, help="This cell's name (LOOM_CELL)")
        if name not in ("status", "backed-up"):
            c.add_argument(
                "--source-env",
                required=True,
                help="The env file of the cell that holds the org (the user's own, mode 0600)",
            )
        c.add_argument("--router", help="The router's URL (default: LOOM_CELL_ROUTER_URL)")
        if name == "apply":
            _add_apply_limits(c)
        if name == "backed-up":
            _add_backups(c)
        c.set_defaults(func=func)


def _seconds(value: str) -> float:
    """A duration as `90`, `90s`, `10m` or `1h`."""
    units = {"s": 1, "m": 60, "h": 3600}
    text = value.strip().lower()
    scale = units.get(text[-1:], 0)
    try:
        seconds = float(text[:-1] if scale else text) * (scale or 1)
    except ValueError:
        raise argparse.ArgumentTypeError(
            f"{value!r} is not a duration (90, 90s, 10m, 1h)"
        ) from None
    if seconds <= 0:
        raise argparse.ArgumentTypeError(f"{value!r} is not a positive duration")
    return seconds


def _add_apply_limits(c: Any) -> None:
    c.add_argument(
        "--max-window",
        type=_seconds,
        default=600.0,
        help="The longest the org's writes may pause before the flip, else the run lifts "
        "(default 10m)",
    )
    c.add_argument(
        "--drain-timeout",
        type=_seconds,
        default=1800.0,
        help="The longest the drain waits for the org's jobs and erasures (default 30m)",
    )
    c.add_argument(
        "--wait",
        type=_seconds,
        default=60.0,
        help="The longest each wait on the source's other sessions runs (default 60s)",
    )


def _instant(value: str) -> datetime:
    """An ISO 8601 time with its offset, as a backup's metadata gives it."""
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        parsed = None
    if parsed is None or parsed.tzinfo is None:
        raise argparse.ArgumentTypeError(f"{value!r} is not an ISO 8601 time with its offset")
    return parsed


def _add_backups(c: Any) -> None:
    c.add_argument(
        "--postgres-start",
        type=_instant,
        required=True,
        help="When this cell's Postgres base backup started, from its own metadata",
    )
    c.add_argument(
        "--postgres-backup", required=True, help="The label of that Postgres base backup"
    )
    c.add_argument(
        "--clickhouse-start",
        type=_instant,
        required=True,
        help="When this cell's ClickHouse backup started: the earliest start among the "
        "backups that cover every database a move copies",
    )

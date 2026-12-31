"""`loom cell move plan|precopy|apply|status|abort|backed-up|remove|recover`: move an org X
from the cell that holds it (C1) to another cell (C2), run with C2's own configuration and
C1's env file (`--source-env`). The steps, the exit codes and why each check exists are in
docs/architecture/cells.md, "Precopy", "Apply", "Removal" and "Restoring a cell a move
names"; `apply` runs in server/cli/cell_move_apply.py, `backed-up` and `remove` in
server/cli/cell_move_remove.py and `recover` in server/cli/cell_move_recover.py. `precopy`
refuses in this build (`RECEIPT_HOLD`); its steps are `precopy` below.
"""

from __future__ import annotations

import argparse
import asyncio
import io
import json
import math
import secrets
import sys
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, replace
from datetime import datetime
from pathlib import Path
from typing import Any
from urllib.parse import quote, urlencode

import httpx
from pydantic import ValidationError

from server.cli import cell as cell_cli
from server.cli import cell_each_state, cell_move_content, cell_move_copy
from server.cli import cell_move_fence as fence
from server.cli import cell_move_inventory as inventory
from server.cli._ch import reads, run_connected, writes
from server.cli._proc import cancel_on_sigterm
from server.cli.cell_update_config import GivenSettings
from server.cli.copy_units import READ_SETTINGS
from server.core import (
    cell,
    cell_ch,
    cell_triggers,
    ch,
    ch_errors,
    ch_names,
    instances,
    org_move,
    org_registry,
    pg,
    pg_instances,
    provider_process,
    star_patterns,
)
from server.core.ch import ExternalCHClient
from server.router import fingerprints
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
    "pass"
)
# An abort's sweeps of this cell before it stops (exit 5).
SWEEPS = 3  # not a setting: rows a third sweep finds come from a run that still writes


class Refused(Exception):
    """A move cannot start or go on as asked (exit 2); a refusal of `plan`'s checks
    changed nothing."""


class Lifted(Exception):
    """`apply` lifted its window before the flip, or stopped before the window began: the
    source serves the org, the target keeps its verified units (exit 3). The text ends with
    what the operator does next; `reason` is the text before it."""

    def __init__(self, reason: str, then: str = "run it again") -> None:
        super().__init__(f"{reason}; {then}")
        self.reason = reason


class Unfinished(Exception):
    """A step after the router's flip failed: the source no longer serves the org, and the
    same command finishes the flip (exit 4)."""


class Blocked(Exception):
    """Something an operator settles holds the move, named (exit 5)."""


class FenceLeft(Exception):
    """A table's lock was not taken to put the move's fence on it, or to drop it: the
    outcome is to run the same command again (exit 4)."""


class StoreUnopened(Exception):
    """A cell's store did not open; names the store and the error's type, never a value
    from the cell's settings (exit 4)."""


class LiftFailed(Exception):
    """`apply` stopped between the drain and the flip and its lift failed: the source's row
    stays under the move, and the same command lifts first (exit 4). The text gives the
    stop's cause."""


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

    async def latest(self, org: str) -> dict[str, Any] | None:
        """X's latest move, in any state."""
        found = (await self.call("GET", f"?org={quote(org, safe='')}"))["moves"]
        return max(found, key=lambda m: m["opened_at"], default=None)

    async def cell(self, name: str) -> dict[str, Any]:
        """A cell's directory row, as `loom cell` reads it; the router's refusal of the read
        is `Refused`, as `call`'s is."""
        from server.cli import cell_control

        try:
            return await cell_control.request(self._router, name, None, "", method="GET")
        except cell_control.RouterRefused as e:
            raise Refused(str(e)) from None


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
    if move is not None and move["state"] == "flipped":
        return f"move {move['move_id']} is flipped; run `loom cell move remove` to end it"
    if move is not None and move["state"] != "open":
        return f"move {move['move_id']} is {move['state']}; run `loom cell move abort` to end it"
    if found["cell"] != source:
        return f"org {org!r} is placed on {found['cell']!r}, not on the source cell {source!r}"
    # Before the first `precopy`: what the router's open would refuse (a cell that does not
    # serve, a closed or full target, a cell in another move).
    return str(found["refusal"])


async def check_stores(cells: Cells, found: dict[str, Any]) -> None:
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


async def check_versions(cells: Cells) -> dict[str, Any]:
    """The two cells' Postgres majors and ClickHouse versions, refused when C2 runs an
    older Postgres major or another ClickHouse version, while no build sends every mutation
    of an org's rows through `ch.mutate_org`, or when a live process of either cell runs a
    build that does not read a move's states or sends such a mutation itself."""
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
    marker = org_move.MUTATIONS_MIGRATION
    if marker is None:
        raise Refused(
            "this build still sends some mutations of an org's rows outside `ch.mutate_org`, "
            "which a move cannot wait for (`org_move.MUTATIONS_MIGRATION`): no move starts"
        )
    for name, conn in ((cells.source.cell, cells.source_pg), (settings.cell, cells.target_pg)):
        _, _, lowest = await pg_instances.below(
            org_move.READER_MIGRATION, marker, live_s=instances.live_window_s(), conn=conn
        )
        if lowest is not None and lowest < org_move.READER_MIGRATION:
            raise Refused(
                f"a live process of cell {name} runs a build before migration "
                f"{org_move.READER_MIGRATION}, which reads a move's states; upgrade it first"
            )
        if lowest is not None:
            raise Refused(
                f"a live process of cell {name} runs a build before migration {marker}, which "
                "sends every mutation of an org's rows through `ch.mutate_org`; upgrade it first"
            )
    return {"pg_format": "binary" if majors[0] == majors[1] else "text", "majors": majors}


async def check_readers(cells: Cells) -> None:
    """Refused while a live process of either cell runs a build that does not read a
    move's states."""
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


# X's upload jobs (`code_scip`, `code_paths`) whose parts are objects in C1's document
# bucket: only the job's payload names them, and this build copies and removes no object.
_BUCKET_PARTS = (
    "SELECT EXISTS (SELECT 1 FROM loom.jobs WHERE org = $1 AND payload->>'parts_in' = 'bucket')"
)


async def blockers(cells: Cells, org: str) -> list[str]:
    """X's rows in a table a move refuses, or whose copy rule this build lacks, X's upload
    jobs whose parts are in C1's bucket, and what stops a move of X's content
    (`cell_move_content.blockers`)."""
    from server.code.domain.index.scip_jobs import RETENTION_DAYS

    found = []
    if await cells.source_pg.fetchval(_BUCKET_PARTS, org):
        found.append(
            f"postgres jobs: holds upload jobs of {org!r} whose parts are objects in the "
            "document bucket, and waits on the objects rule; the retention sweep deletes "
            f"each job and its parts {RETENTION_DAYS} days after its upload"
        )
    for store, tables in (("postgres", inventory.POSTGRES), ("clickhouse", inventory.CLICKHOUSE)):
        waits = inventory.waiting(tables, inventory.COPIED)
        refused = {n for n, t in tables.items() if t.klass == "refused"}
        for name in sorted(waits.keys() | refused):
            if tables[name].finder != inventory.BY_ORG:
                continue
            if await _has_rows(cells, org, store, name):
                why = f"waits on the {waits[name]} rule" if name in waits else "stops a move"
                found.append(f"{store} {name}: holds rows of {org!r} and {why}")
    return found + await cell_move_content.blockers(cells, org)


async def tables(
    cells: Cells, klasses: frozenset[str] = inventory.PRECOPIED
) -> tuple[list[cell_move_copy.PgTable], list[cell_move_copy.ChTable]]:
    """Every table of `klasses` this build copies (precopy's by default), as both cells
    store it."""
    pg_tables = []
    for name in inventory.copied_now(inventory.POSTGRES, klasses):
        children = sorted(c for c, t in inventory.POSTGRES.items() if t.parent == name)
        pg_tables.append(
            await cell_move_copy.pg_table(cells.source_pg, cells.target_pg, name, children)
        )
    ch_tables = []
    for name in inventory.copied_now(inventory.CLICKHOUSE, klasses):
        staged = inventory.CLICKHOUSE[name].rule == inventory.STAGED
        ch_tables.append(
            await cell_move_copy.ch_table(
                cells.source_ch, cells.target_ch, name, cells.databases(), staged=staged
            )
        )
    return pg_tables, ch_tables


def _configures(row: dict[str, Any], org: str) -> bool:
    """Whether a cell's directory row names `org` as configured in its current or next
    fingerprint."""
    return org in fingerprints.configured_orgs([row.get("current_fp"), row.get("next_fp")])


async def configured_step(directory: Directory, source: str, org: str) -> str:
    """The step a move of a configured org needs before its drain: '' when the `source`
    cell's configuration does not name it. The first cell keeps its configured orgs
    (refused); a later cell drops the org with `loom cell update` first, since after the
    flip its later updates would refuse an org placed in another cell."""
    row = await directory.cell(source)
    if not _configures(row, org):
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
    org must be this cell's too: the same entry (its JWKS URL, keys and required claims),
    with `orgs` that match it."""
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


@dataclass
class Planned:
    """What `plan`'s checks found: X's move that has not ended (None before the first
    `precopy`), the Postgres copy format and majors, and every table precopy copies."""

    move: dict[str, Any] | None
    pg_format: str
    majors: list[int]
    pg_tables: list[cell_move_copy.PgTable]
    ch_tables: list[cell_move_copy.ChTable]
    # The step a move of C1's configured org needs before `apply` ('' for none).
    before_apply: str = ""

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
            **({"before_apply": self.before_apply} if self.before_apply else {}),
        }


async def plan(cells: Cells, directory: Directory, org: str) -> Planned:
    """Every check a move makes before it changes anything; `Refused` names the first."""
    found = await directory.check(org, str(cells.source.cell), str(settings.cell))
    if reason := _directory_refusal(cells, org, found):
        raise Refused(reason)
    await check_stores(cells, found)
    versions = await check_versions(cells)
    move = found["move"]
    await _holds(cells, org, move["move_id"] if move else "")
    if reason := issuer_refusal(cells.source, org):
        raise Refused(reason)
    needs = await configured_step(directory, str(cells.source.cell), org)
    if found_rows := await blockers(cells, org):
        raise Refused("; ".join(found_rows))
    pg_tables, ch_tables = await tables(cells)
    return Planned(move, versions["pg_format"], versions["majors"], pg_tables, ch_tables, needs)


# --- Tenancy rows -------------------------------------------------------------------------


async def write_tenancy(conn: Any, sql: str, *args: Any) -> str:
    """One write of a tenancy row, under the writer contract of `loom.orgs`: the seq lock,
    then a fresh `change_seq` ($1 of `sql`)."""
    async with conn.transaction():
        await conn.execute("SELECT pg_advisory_xact_lock($1)", org_registry.ORGS_SEQ_LOCK)
        seq = await conn.fetchval("SELECT nextval('loom.orgs_change_seq')")
        return str(await conn.execute(sql, seq, *args))


async def put_fences(cells: Cells) -> None:
    """Put the move's fence (`cell_triggers.put_fence`) on both cells' tables, C1's first:
    from here to the move's end each write of an org there is judged by its tenancy row."""
    for name, conn in (("source", cells.source_pg), ("target", cells.target_pg)):
        if left := await cell_triggers.put_fence(conn):
            raise FenceLeft(f"the move's fence is not on the {name} cell's {', '.join(left)}")


async def drop_fences(cells: Cells) -> None:
    """Drop the move's fence from both cells' tables, once the move holds neither."""
    for name, conn in (("source", cells.source_pg), ("target", cells.target_pg)):
        if left := await cell_triggers.drop_fence(conn):
            raise FenceLeft(f"the move's fence is still on the {name} cell's {', '.join(left)}")


def run_owners(record: dict[str, Any]) -> list[str]:
    """Every run's owner the move's record lists: the only owners a run takes a tenancy row
    from. An abort writes its owner on the rows before the router lists it, so a row whose
    owner the record does not list as a run's is an abort's."""
    return sorted(o for o, held in record["owners"].items() if held.get("kind") == "run")


async def own_rows(cells: Cells, move: cell_move_copy.Move, record: dict[str, Any]) -> None:
    """Write the run's owner on both cells' rows of the org, C1's first: C1's row takes the
    move where it names none yet, C2's becomes `incoming` where it is a row an earlier move
    left `moved`, or none. A row an abort holds refuses (exit 2), as does one of another
    move; C2's row `held` under the move (the flip committed) is left as it is."""
    runs = run_owners(record)
    status = await write_tenancy(
        cells.source_pg,
        "UPDATE loom.tenancy SET move_id = $3, owner = $4, change_seq = $1, state_at = now() "
        "WHERE org = $2 AND ((state = 'held' AND move_id IS NULL) "
        "OR (move_id = $3 AND owner = ANY($5::text[])))",
        move.org,
        move.move_id,
        move.owner,
        runs,
    )
    if status != "UPDATE 1":
        raise Refused(
            f"the source cell's row of {move.org!r} names another move or an abort: run "
            "`plan`, or `abort` to finish an abort"
        )
    found = await cells.target_pg.fetchrow(_TENANCY, move.org)
    if found is not None and found["state"] == org_move.HELD and found["move_id"] == move.move_id:
        return
    status = await write_tenancy(
        cells.target_pg,
        "INSERT INTO loom.tenancy AS t (org, state, move_id, owner, peer_cell, state_at, "
        "change_seq) VALUES ($2, 'incoming', $3, $4, $5, now(), $1) "
        "ON CONFLICT (org) DO UPDATE SET state = 'incoming', move_id = $3, owner = $4, "
        "peer_cell = $5, peer_host = NULL, state_at = now(), change_seq = $1 "
        "WHERE t.state = 'moved' OR (t.state = 'incoming' AND t.move_id = $3 "
        "AND t.owner = ANY($6::text[]))",
        move.org,
        move.move_id,
        move.owner,
        str(cells.source.cell),
        runs,
    )
    if status != "INSERT 0 1":
        raise Refused(
            f"this cell's row of {move.org!r} is another move's or an abort's: run `plan`, "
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
            # 'none' fails as 'throw' does for a server that did not finish, whatever a
            # profile says, but sends no status rows first: an error after them comes
            # mid-body over HTTP, which the client takes for a dropped connection and sends
            # the statement again (`org_content.drop_cache`).
            settings={"distributed_ddl_output_mode": "none"},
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
    """Open the move or take it over, put its fence on both cells' tables, mark both tenancy
    rows, clear X at C2 on the move's first pass and copy every table, each recorded unit C1
    no longer lists deleted at C2; a ClickHouse unit's reads take `threads`. Answers the
    units copied and, of them, the ones left unrecorded for the next pass or the delta after
    the hold, as `status` counts them. `cmd_precopy` refuses before it (`RECEIPT_HOLD`)."""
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
    await put_fences(cells)
    await own_rows(cells, move, record)
    # The staging tables of the runs it replaced, whose statements the takeover ended.
    await drop_staging_tables(cells)
    if not await _recorded(cells.target_pg, move):
        await clear(cells, move)
    units, unrecorded = await copy_all(
        cells, move, planned.pg_tables, planned.ch_tables, planned.pg_format, threads
    )
    return {
        **planned.answer(org, str(cells.source.cell)),
        "move_id": move.move_id,
        "units": units,
        "unrecorded": unrecorded,
    }


async def copy_all(
    cells: Cells,
    move: cell_move_copy.Move,
    pg_tables: list[cell_move_copy.PgTable],
    ch_tables: list[cell_move_copy.ChTable],
    fmt: str,
    threads: int,
) -> tuple[int, int]:
    """Copy every table of `pg_tables` and `ch_tables` from C1, each recorded unit C1 no
    longer lists deleted at C2, a ClickHouse unit's reads taking `threads`; the units
    copied and, of them, the ones left unrecorded because C1 changed them during the read."""
    units = unrecorded = 0
    for pt in pg_tables:
        units += await cell_move_copy.copy_pg_table(
            cells.source_pg, cells.target_pg, move, pt, fmt=fmt
        )
    for ct in ch_tables:
        copied, left = await cell_move_copy.copy_ch_table(
            cells.source_ch, cells.target_ch, cells.target_pg, move, ct, threads=threads
        )
        units += copied
        unrecorded += left
    return units, unrecorded


async def _recorded(conn: Any, move: cell_move_copy.Move) -> bool:
    return bool(
        await conn.fetchval(
            "SELECT EXISTS (SELECT 1 FROM loom.cell_move_units WHERE org = $1 AND move_id = $2)",
            move.org,
            move.move_id,
        )
    )


async def clear(
    cells: Cells, move: cell_move_copy.Move, *, postgres: bool = True, clickhouse: bool = True
) -> list[str]:
    """X's rows at C2 in every table a move clears, of the stores named, where a read finds
    one, and the unit records of any earlier move of X; the tables it found rows of X in.
    Reads C2 alone, so a column C1 has and C2 lacks stops no clear."""
    async with cells.target_pg.transaction():
        await cell_move_copy.as_move(cells.target_pg, move)
        await cells.target_pg.execute(
            "DELETE FROM loom.cell_move_units WHERE org = $1 AND move_id <> $2",
            move.org,
            move.move_id,
        )
    found = [
        n
        for n in (inventory.cleared(inventory.POSTGRES) if postgres else [])
        if await cell_move_copy.clear_pg(cells.target_pg, move, n)
    ]
    if not clickhouse:
        return found
    for name in inventory.cleared(inventory.CLICKHOUSE):
        table = await cell_move_copy.ch_target(cells.target_ch, name, cells.databases().target)
        if table is not None and await cell_move_copy.clear_ch(cells.target_ch, table, move.org):
            found.append(name)
    return found


async def drop_staging_tables(cells: Cells) -> list[str]:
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
        found = await drop_staging_tables(cells) + await clear(cells, move)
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
    """End X's open or flipping move: C2's row taken first, so a flip that has not
    committed there never will, then C1's and the router's; the router's record (C2's
    count of placed orgs given back); C1's constraints and its row `held`, so C1 serves X
    again while C2 is emptied; C2's copy and its row (`moved`, naming C1); only then C1's
    row with no move; then the move's fence and its hold on both cells. Each step is one a
    second run repeats or finds done; a move whose cells are let go has ended, and a later
    run refuses it."""
    found = await directory.check(org, str(cells.source.cell), str(settings.cell))
    await check_stores(cells, found)
    record = found["move"]
    if record is None:
        raise Refused(f"org {org!r} has no open move")
    if record["state"] not in ("open", "flipping", "aborted"):
        raise Refused(
            f"move {record['move_id']} is {record['state']}; it flipped, and ends by removal"
        )
    if (record["from_cell"], record["to_cell"]) != (cells.source.cell, settings.cell):
        raise Refused(f"move {record['move_id']} is not from the source cell to this one")
    owner = new_owner("abort")
    await end_before_flip(cells, directory, record, owner)
    released = await directory.call(
        "POST", f"/{record['move_id']}/release", {"owner": owner["owner"]}
    )
    return {"org": org, "move_id": record["move_id"], "state": released["state"]}


async def end_before_flip(
    cells: Cells, directory: Directory, record: dict[str, Any], owner: dict[str, str]
) -> None:
    """`abort`'s steps under `owner`, an abort's or a `recover`'s that already took the
    move over, all but `release`, which the caller posts: a `recover` settles the move
    first. C2's row may also read `sealed`: a restore of C2 sealed it."""
    org = record["org"]
    move = cell_move_copy.Move(record["move_id"], owner["owner"], org)
    # A run's flip at C2 compares its own owner, so from this commit it cannot flip; the
    # read after it sees a flip that committed first.
    await write_tenancy(
        cells.target_pg,
        "UPDATE loom.tenancy SET owner = $3, change_seq = $1 "
        "WHERE org = $2 AND move_id = $4 AND state IN ('incoming', 'moved', 'sealed')",
        org,
        move.owner,
        move.move_id,
    )
    target = await cells.target_pg.fetchrow(_TENANCY, org)
    if (
        target is not None
        and target["move_id"] == move.move_id
        and target["state"] == org_move.HELD
    ):
        raise Refused(
            f"this cell serves {org!r} under move {move.move_id}: the flip committed, so "
            "`loom cell move apply` finishes it"
        )
    await write_tenancy(
        cells.source_pg,
        "UPDATE loom.tenancy SET owner = $3, change_seq = $1 WHERE org = $2 AND move_id = $4",
        org,
        move.owner,
        move.move_id,
    )
    record = await claim(cells, directory, record, owner)
    if record["state"] in ("open", "flipping"):
        await directory.call("POST", f"/{move.move_id}/abort", {"owner": move.owner})
    # No flip can commit now, so C1 serves X again before C2's delete, which can take long.
    # Its row names the move until C2 holds nothing of X, for the receipt hold `precopy`
    # waits for (`RECEIPT_HOLD`).
    c1 = await fence.side(cells.source_ch, str(cells.source.ch_cluster or ""))
    await fence.drop(c1, cells.databases().source.values(), move.move_id, fence.DROP_S)
    await write_tenancy(
        cells.source_pg,
        "UPDATE loom.tenancy SET state = 'held', change_seq = $1, state_at = now() "
        "WHERE org = $2 AND move_id = $3 AND state IN ('draining', 'moving', 'sealed')",
        org,
        move.move_id,
    )
    await _empty_target(cells, move)
    async with cells.target_pg.transaction():
        await cell_move_copy.as_move(cells.target_pg, move)
        await cells.target_pg.execute(
            "DELETE FROM loom.cell_move_units WHERE org = $1 AND move_id = $2", org, move.move_id
        )
        # The registry row the flip wrote here (`apply`'s 9a); C2's row refuses X anyway.
        await cells.target_pg.execute("DELETE FROM loom.orgs WHERE org = $1", org)
    await write_tenancy(
        cells.target_pg,
        "UPDATE loom.tenancy SET state = 'moved', peer_cell = $3, state_at = now(), "
        "change_seq = $1 WHERE org = $2 AND move_id = $4 "
        "AND state IN ('incoming', 'moved', 'sealed')",
        org,
        str(cells.source.cell),
        move.move_id,
    )
    await write_tenancy(
        cells.source_pg,
        "UPDATE loom.tenancy SET move_id = NULL, owner = NULL, change_seq = $1, "
        "state_at = now() WHERE org = $2 AND move_id = $3 AND state = 'held'",
        org,
        move.move_id,
    )
    # The marks a write that read `draining` or `moving` committed during C2's delete too.
    async with cells.source_pg.transaction():
        for table in ("cell_move_dirty", "cell_move_claimed"):
            await cells.source_pg.execute(
                f"DELETE FROM loom.{table} WHERE move_id = $1", move.move_id
            )
    await drop_fences(cells)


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
            # SIGTERM stops the step as Ctrl-C does, so `apply` lifts what it fenced.
            result = await cancel_on_sigterm(step(cells, Directory(router)))
        except (Refused, cell_move_copy.NotCopyable) as e:
            print(f"{name}: refused: {e}", file=sys.stderr)
            return 2
        except Lifted as e:
            print(f"{name}: lifted: {e}", file=sys.stderr)
            return 3
        except (cell_move_copy.CopyFailed, Blocked) as e:
            print(f"{name}: stopped: {e}", file=sys.stderr)
            return 5
        except LiftFailed as e:
            print(f"{name}: stopped: {e}; run the same command again", file=sys.stderr)
            return 4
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


def cmd_apply(args: argparse.Namespace) -> int:
    from server.cli import cell_move_apply

    if args.threads <= 0:
        print("loom cell move apply: --threads is a positive number", file=sys.stderr)
        return 2
    limits = cell_move_apply.Limits(
        max_window=args.max_window, drain_timeout=args.drain_timeout, wait=args.wait
    )
    return _run(
        args,
        lambda cells, d: cell_move_apply.apply(cells, d, args.org, limits, threads=args.threads),
    )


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
    org_free: Any,
) -> int:
    """A command that reads or writes the router's record alone, with C2's configuration."""
    if reason := _args_problem(args.org, args.to):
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

    return run_connected(run, org_free=org_free)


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
    p = csub.add_parser("move", help="Move an org from another cell to this one.")
    msub = p.add_subparsers(dest="move_cmd", required=True)
    commands = (
        ("plan", cmd_plan, "Check what moving the org needs; change nothing."),
        ("precopy", cmd_precopy, "Copy the org's rows; refused in this build."),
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
        if name == "abort":
            c.add_argument(
                "--statement-timeout",
                type=float,
                default=3600.0,
                help="The deadline in seconds of each ClickHouse statement, which may delete "
                "one whole partition of the org's rows (default 3600)",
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
    if not math.isfinite(seconds) or seconds <= 0:
        raise argparse.ArgumentTypeError(f"{value!r} is not a positive, finite duration")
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
    c.add_argument(
        "--threads",
        type=int,
        default=4,
        help="ClickHouse max_threads for the copy's reads (default 4)",
    )


def instant(value: str) -> datetime:
    """An ISO 8601 time with its offset, as a backup's metadata gives it: the router's
    parser as an argparse type."""
    from server.router.moves import instant as parse

    if (parsed := parse(value)) is None:
        raise argparse.ArgumentTypeError(f"{value!r} is not an ISO 8601 time with its offset")
    return parsed


def _add_backups(c: Any) -> None:
    c.add_argument(
        "--postgres-start",
        type=instant,
        required=True,
        help="When this cell's Postgres base backup started, from its own metadata",
    )
    c.add_argument(
        "--postgres-backup", required=True, help="The label of that Postgres base backup"
    )
    c.add_argument(
        "--clickhouse-start",
        type=instant,
        required=True,
        help="When this cell's ClickHouse backup started: the earliest start among the "
        "backups that cover every database a move copies",
    )

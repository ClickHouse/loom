"""`loom cell retire --cell C`: take an emptied later cell out of service
(docs/operations/postgres.md, "Leaving a Postgres major"). Run it with C's own
configuration once every org C held has moved away or been deleted. At C it reads:

- every `loom.tenancy` row: `moved` (the org moved away) or `held` by an org placed on C,
  which the router then requires to be deleted;
- the rows left of each org C held: none for a moved org in the tables its move's removal
  empties (`cell_move_remove.residues`), and none for a deleted org in the tables its
  deletion empties (`org_scope`, the census the deletion closed on);
- the objects left of each org under its prefixes in C's document bucket: none. A deleted
  org's go with its deletion. A moved org's are deleted by hand: removal deletes none, and
  no row names them, since a move refuses an org whose rows name an object in C's bucket.

Then, under C's control claim, the router records C `retired` (`directory.retire`), refused
unless C is a serving later cell, closed, with no org counted on it, no move holding it, no
placement but deleted orgs' and no configured org. Each refusal names what clears it. The
operator then stops C's processes and deletes C's Postgres service and document bucket (or
C's prefix in a shared one); C's ClickHouse service keeps the moved orgs' audit rows to
their retention.
"""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Sequence
from typing import Any

import httpx

from server.cli import cell as cell_cli
from server.cli import cell_control
from server.cli._ch import reads, run_connected
from server.core import org_move, pg
from server.core.ch import decision_reads, query_tag
from server.core.listed_names import quoted_name
from server.router import directory
from server.settings import settings

# The tag of the census's count of a deleted org's tables, which repeats its deletion's.
TAG = "cli.cell_retire"
# Orgs a refusal names.
_NAMED = 5  # not a setting: an operator's line
_MOVED = "moved"
# The tenancy states a retired cell may hold: an org deleted here, or moved away.
_SETTLED = (org_move.HELD, _MOVED)


def _fields(row: dict[str, Any]) -> dict[str, Any]:
    """The operator's read of a cell's row, in `directory.retire_refusal`'s shape."""
    return {
        "is_first": row["is_first"],
        "state": row["state"],
        "closed": row.get("closed"),
        "placed": row["placed_orgs"],
        "current_fp": row["current_fp"],
        "next_fp": row["next_fp"],
    }


def _named(items: Sequence[str]) -> str:
    more = f" and {len(items) - _NAMED} more" if len(items) > _NAMED else ""
    return ", ".join(items[:_NAMED]) + more


async def tenancy(conn: Any) -> tuple[list[str], list[str]]:
    """The orgs C holds `held` and those it holds `moved`; refused on any other state, a
    move's state that only an unfinished move or its recovery leaves."""
    rows = await conn.fetch("SELECT org, state FROM loom.tenancy ORDER BY org")
    held = [str(r["org"]) for r in rows if r["state"] == org_move.HELD]
    moved = [str(r["org"]) for r in rows if r["state"] == _MOVED]
    if other := [
        f"{quoted_name(r['org'])} ({r['state']})" for r in rows if r["state"] not in _SETTLED
    ]:
        raise cell_control.refused(
            f"orgs are in a move here: {_named(other)}; end each move (`loom cell move`) first"
        )
    return held, moved


async def placed_elsewhere(router: httpx.URL, cell: str, held: list[str]) -> list[str]:
    """The orgs C holds `held` that the directory places on another cell or on none: rows a
    restore settles, which retirement does not judge."""
    from server.cli.cell_move import Directory
    from server.router.moves import SETTLED_MAX

    found: list[str] = []
    for i in range(0, len(held), SETTLED_MAX):
        answer = await Directory(router).call(
            "POST", "/placed", {"cell": cell, "orgs": held[i : i + SETTLED_MAX]}
        )
        found += [
            f"{quoted_name(org)} ({placed['cell'] or 'nowhere'})"
            for org, placed in answer["orgs"].items()
            if placed["cell"] != cell
        ]
    return sorted(found)


async def deleted_rows(orgs: list[str]) -> dict[str, list[str]]:
    """Each deleted org's tables still holding its rows: every table of its deletion's
    census (`org_scope.deletion_tables`), counted by `org_scope.count_left` in the
    deletion's own batches of `org_delete.ORGS_PER_DELETE` orgs, then every Postgres batch
    table."""
    from server.erasure.app.org_delete import ORGS_PER_DELETE
    from server.erasure.store import org_scope

    left: dict[str, list[str]] = {}
    with decision_reads(), query_tag(TAG):  # a short count would retire a cell with rows live
        tables = await org_scope.deletion_tables()
        for i in range(0, len(orgs), ORGS_PER_DELETE):
            batch = orgs[i : i + ORGS_PER_DELETE]
            for table in tables:
                for org in await org_scope.count_left(table, batch):
                    left.setdefault(org, []).append(table)
    for org in orgs:
        if found := await org_scope.pg_counts(org):
            left.setdefault(org, []).extend(sorted(found))
    return left


async def moved_rows(conn: Any, ch: Any, orgs: list[str]) -> dict[str, list[str]]:
    """Each moved org's tables still holding its rows, as its move's removal proves it."""
    from server.cli import cell_move_remove
    from server.cli.cell_restore_moves import cell_store

    return await cell_move_remove.residues(cell_store(conn, ch), orgs)


async def objects(orgs: list[str]) -> list[str]:
    """The prefixes of C's document bucket (and its compiler-tier upload bucket) that still
    hold an object of an org C held, as the first listing page under each shows it."""
    from server.core import object_store
    from server.erasure.store import org_scope

    found = []
    for org in orgs:
        found += [f"{prefix} ({n})" for prefix, n in (await org_scope.object_residue(org)).items()]
        if n := await org_scope.part_residue(org):
            found.append(f"{object_store.scip_org_prefix(org)} ({n})")
    return found


async def census(conn: Any, ch: Any, router: httpx.URL, cell: str) -> dict[str, int]:
    """Refused unless C holds nothing of any org: its counts when it holds nothing."""
    held, moved = await tenancy(conn)
    if strays := await placed_elsewhere(router, cell, held):
        raise cell_control.refused(
            f"orgs are held here but placed elsewhere: {_named(strays)}; `loom cell restore` "
            "settles such a row by its placement"
        )
    rows = {**await deleted_rows(held), **await moved_rows(conn, ch, moved)}
    if rows:
        named = [
            f"{quoted_name(org)} in {', '.join(tables[:3])}" for org, tables in sorted(rows.items())
        ]
        raise cell_control.refused(
            f"rows of orgs it held are left: {_named(named)}; a moved org's move ends with "
            "`loom cell move remove`, a deleted org's with its deletion job (`loom org erase`)"
        )
    if left := await objects(held):
        raise cell_control.refused(
            f"objects of deleted orgs are left in the bucket: {_named(left)}; each goes with "
            "its org's deletion job (`loom org erase`)"
        )
    if left := await objects(moved):
        raise cell_control.refused(
            f"objects of moved orgs are left in the bucket: {_named(left)}; a move refuses "
            "an org whose rows name an object here, so no row names these: delete them"
        )
    return {"deleted_orgs": len(held), "moved_orgs": len(moved)}


async def retire(
    cell: str, router: httpx.URL, ch: Any, transport: httpx.AsyncBaseTransport | None = None
) -> dict[str, Any]:
    async def work(owner: cell_control.Owner) -> dict[str, Any]:
        conn = owner.conn

        async def call(path: str, body: dict[str, Any]) -> dict[str, Any]:
            return await cell_control.request(router, cell, transport, path, body)

        row = await cell_control.request(router, cell, transport, "", method="GET")
        if reason := directory.retire_refusal(cell, _fields(row)):
            raise cell_control.refused(reason)
        await cell_control.paired(conn, row)
        counted = await census(conn, ch, router, cell)
        row = await cell_control.claim(conn, call, row)
        await cell_control.check_lock(conn)
        answer = await call("/retire", cell_control.preconditions(row))
        return {**answer, **counted}

    return await cell_control.run("retire", work)


def cmd_retire(args: argparse.Namespace) -> int:
    name = "loom cell retire"
    if args.cell != settings.cell:
        print(
            f"{name}: run it with the configuration of cell {args.cell!r} (LOOM_CELL={args.cell})",
            file=sys.stderr,
        )
        return 2
    if not pg.enabled() or not settings.pg_dsn:
        print(f"{name}: a cell runs LOOM_STORAGE_AUTHORITY=postgres", file=sys.stderr)
        return 2
    router = cell_cli.cell_router(args)
    if isinstance(router, int):
        return router
    try:
        answer = run_connected(
            lambda ch: retire(args.cell, router, ch),
            org_free=reads("reads what the cell holds before it leaves service"),
        )
    except cell_control.Refused as e:
        print(f"{name}: refused: {e}", file=sys.stderr)
        return 1
    except Exception as e:  # noqa: BLE001 — an unknown outcome names its retry
        print(
            f"{name}: stopped ({type(e).__name__}: {e}); run it again: once the cell is "
            "retired a rerun answers that it is",
            file=sys.stderr,
        )
        return 1
    print(json.dumps(answer, indent=2, sort_keys=True))
    return 0


def add_retire_parser(csub: Any) -> None:
    retire_p = csub.add_parser(
        "retire", help="Take an emptied later cell out of service (run with its configuration)."
    )
    retire_p.add_argument("--cell", required=True, help="The cell to retire (its LOOM_CELL)")
    retire_p.add_argument("--router", help="The router's URL (default: LOOM_CELL_ROUTER_URL)")
    retire_p.set_defaults(func=cmd_retire)

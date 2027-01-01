"""`loom cell move recover`: end a move that a restore of either cell stopped
(docs/architecture/cells.md, "Restoring a cell a move names"). `loom cell restore` at a
cell a move names writes a restore's owner on the router's move, records on it what it
found (the org's row as the store came back, the points of the stores it restored) and
then seals the org's row at that cell under that owner; no command of the move but
`recover` and `status` goes on until a `recover` settles those records.

`recover` takes the move over and ends it by its state at the router:

- **`open` or `aborted`:** C1 stays the authority, and the move ends as `abort` ends it:
  C1's constraints dropped and its row `held`, then C2 emptied of the org and its row
  `moved` naming C1. The router then settles the restores and only then lets the move's
  cells go, so `check` finds every move a restore stopped; `abort` frees the cells of one a
  run left settled.
- **`flipping` or `flipped`:** C2 is or becomes the authority, and the move's fence goes
  on both cells again, since a restore may bring their tables back without it. C1 holds
  every write it acknowledged under its sealed row until removal starts. Each of C2's
  stores is judged by the restores of C2 no `recover` has settled, on its own rule. C2's
  Postgres by the org's row as it came back, read through the seals of earlier restores:
  `held` under the move (9c committed) holds the copy and every write C2 accepted up to
  its point, and any other row holds no write C2 accepted. C2's ClickHouse only when a
  restore names its point, since a store restored is one given a point: a point an hour or
  more past the store's W (the flip, or the end of its last copy again) holds the copy, a
  point before an hour past the flip may lack it, and a point between the two, which may
  hold writes C2 took while the store lacked the copy, is refused. Unless C2's row is
  `held` under the move already, each store judged lacking, and only it, is copied again
  from C1, whole, as precopy's first pass copies (C1 has taken no write of the org since
  its seal), and C2's registry row (9a) and task stamps (9b) are written again, since a
  run may have stopped before them. Then C2's row turns `held`, the router moves the
  placement, C1's row turns `moved`, and the router settles the restores and records the
  end of each store's copy again as its W, which clears the recorded backups. The move
  goes on to `backed-up` and `remove`. Once removal has started C1's copy is no longer
  whole, and `recover` stops (exit 5), naming the backup to restore a lacking store from;
  where removal finished at C1, its row `moved` with no move, `recover` leaves C1 alone
  and `remove` then ends the move.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any

from server.cli import cell_move as move
from server.cli import cell_move_apply as apply
from server.cli import cell_move_content, cell_move_copy
from server.cli import cell_move_inventory as inventory
from server.cli import cell_move_remove as remove
from server.core import org_move
from server.router import moves
from server.settings import settings

Refused, Blocked = move.Refused, move.Blocked
_AFTER = timedelta(seconds=moves.BACKUP_AFTER_FLIP_S)
_NAMES = {"postgres": "Postgres", "clickhouse": "ClickHouse"}
# A copy again's ClickHouse read threads, as `apply`'s default.
_THREADS = 4  # not a setting: `apply --threads` is the one that varies
# The steps that go on with a move no restore stopped, by each state the router's check
# answers: `abort` refuses a flipped move, and `apply` and `remove` an aborted one.
_STEPS = {
    "open": "`loom cell move apply` or `loom cell move abort`",
    "flipping": "`loom cell move apply` or `loom cell move abort`",
    "flipped": "`loom cell move apply` or `loom cell move remove`",
    "aborted": "`loom cell move abort` to end it",
}


def flip_time(found: dict[str, Any]) -> datetime:
    """T: the flip's time once the placement moved, else the start of `flipping` (9a),
    which comes after the last pass."""
    return datetime.fromisoformat(found["flipped_at"] or found["state_at"])


def watermark(found: dict[str, Any], store: str) -> datetime:
    """The target store's W: T, or the end of `recover`'s last copy again of it."""
    copied = found[f"{store}_copied_at"]
    return moves.watermark(flip_time(found), datetime.fromisoformat(copied) if copied else None)


def check_recorded(found: dict[str, Any]) -> None:
    """Refuse a move whose restore owner recorded nothing: that restore stopped before its
    record, and so before its seal, and runs again."""
    owner = found["owner"]
    if found["owners"].get(owner, {}).get("kind") == moves.RESTORE and not any(
        r["owner"] == owner for r in found["restores"]
    ):
        raise Refused(
            f"the restore that stopped move {found['move_id']} recorded nothing: run "
            "`loom cell restore` again"
        )


def came_back(records: list[dict[str, Any]], i: int) -> dict[str, Any]:
    """The org's row as the restore of `records[i]` found it, read through the seals of
    earlier restores: a row sealed under a restore's owner is the row that restore found."""
    row = records[i]["row"] or {}
    for earlier in reversed(records[:i]):
        if row.get("state") == "sealed" and row.get("owner") == earlier["owner"]:
            row = earlier["row"] or {}
    return row


def lacking(found: dict[str, Any]) -> dict[str, str]:
    """The target's stores that may lack the move's copy, each with why, by the restores of
    the target no `recover` has settled; empty when no such restore lost it."""
    ours = [(i, r) for i, r in enumerate(found["restores"]) if r["cell"] == found["to_cell"]]
    records = [r for _, r in ours]
    fresh = [k for k, (i, _) in enumerate(ours) if i >= found["settled"]]
    if not fresh:
        return {}
    out: dict[str, str] = {}
    row = came_back(records, fresh[-1])
    if (row.get("state"), row.get("move_id")) != (org_move.HELD, found["move_id"]):
        out["postgres"] = (
            f"its Postgres came back with the org's row {row.get('state') or 'absent'}, "
            "before the flip's switch committed there"
        )
    points = [records[k]["clickhouse_point"] for k in fresh if records[k]["clickhouse_point"]]
    if points:
        point = datetime.fromisoformat(points[-1])
        flip_hour = flip_time(found) + _AFTER
        whole_from = watermark(found, "clickhouse") + _AFTER
        if point < flip_hour:
            out["clickhouse"] = (
                f"its ClickHouse point {point.isoformat()} is before {flip_hour.isoformat()}, "
                "an hour past the flip"
            )
        elif point < whole_from:
            raise Blocked(
                f"this cell's ClickHouse point {point.isoformat()} lies between an hour past "
                f"the flip and {whole_from.isoformat()}, an hour past its last copy again, so "
                "it may hold writes this cell took while it lacked the copy: restore its "
                f"ClickHouse from a backup that started at or after {whole_from.isoformat()}, "
                f"or before {flip_hour.isoformat()}, run `loom cell restore` with its point, "
                "then `recover` again"
            )
    return out


def restore_again(found: dict[str, Any], lacks: dict[str, str]) -> str:
    """Why `recover` stops once removal has started, naming the backups to restore from."""
    stores = [
        f"its {_NAMES[store]} from a backup that started at or after "
        f"{(watermark(found, store) + _AFTER).isoformat()}"
        for store in sorted(lacks)
    ]
    backup = found["backups"] or {}
    recorded = (
        f" (the backups `backed-up` recorded pass: Postgres {backup['postgres_backup']}, "
        f"ClickHouse started {backup['clickhouse_start']})"
        if backup
        else ""
    )
    return (
        f"this cell's restored stores may lack the move's copy: {'; '.join(lacks.values())}, "
        f"and the source's removal has started. Restore {' and '.join(stores)}{recorded}, "
        "run `loom cell restore` with their points, then `recover` again"
    )


async def _take_rows(cells: move.Cells, the: cell_move_copy.Move, *, source: bool) -> None:
    """The recover's owner on the org's rows under the move: C2's `sealed` (a restore's),
    `incoming` or `held`, and C1's `sealed` or `moved` when `source` is set."""
    rows = [(cells.target_pg, ["sealed", "incoming", "held"])]
    if source:
        rows.append((cells.source_pg, ["sealed", "moved"]))
    for conn, states in rows:
        await move.write_tenancy(
            conn,
            "UPDATE loom.tenancy SET owner = $3, change_seq = $1 WHERE org = $2 "
            "AND move_id = $4 AND state = ANY($5::text[])",
            the.org,
            the.owner,
            the.move_id,
            states,
        )


async def _removed_at_source(cells: move.Cells, found: dict[str, Any]) -> bool:
    """Whether removal finished at C1: it started, and C1's row is `moved` here with its
    move cleared, which removal does last at C1, before the router ends the move."""
    if not found["removing_at"]:
        return False
    row = await cells.source_pg.fetchrow(remove.ROW, found["org"])
    return row is not None and (row["state"], row["move_id"], row["peer_cell"]) == (
        "moved",
        None,
        settings.cell,
    )


async def _held(cells: move.Cells, the: cell_move_copy.Move) -> bool:
    row = await cells.target_pg.fetchrow(remove.ROW, the.org)
    return row is not None and (row["state"], row["move_id"]) == (org_move.HELD, the.move_id)


async def _before_switch(
    cells: move.Cells, directory: move.Directory, the: cell_move_copy.Move, stores: dict[str, str]
) -> int:
    """What C2's switch needs once its row is not `held` under the move: the row
    `incoming` under the recover, C2's copy of the org in each of `stores` made again from
    C1, whole (the org's rows in those stores cleared as the first pass clears them, every
    unit copied), then 9a and 9b, which a run may have stopped before. A store not named
    keeps what it holds, the writes C2 accepted included. The units copied."""
    status = await move.write_tenancy(
        cells.target_pg,
        "UPDATE loom.tenancy SET state = 'incoming', change_seq = $1 WHERE org = $2 "
        "AND move_id = $3 AND owner = $4 AND state IN ('sealed', 'incoming')",
        the.org,
        the.move_id,
        the.owner,
    )
    if status != "UPDATE 1":
        raise Blocked(
            f"this cell's row of {the.org!r} is neither sealed nor incoming under the move"
        )
    units = 0
    if stores:
        fmt = (await move.check_versions(cells))["pg_format"]
        pg_tables, ch_tables = await move.tables(cells, inventory.PRECOPIED | {"window"})
        postgres, clickhouse = "postgres" in stores, "clickhouse" in stores
        await move.clear(cells, the, postgres=postgres, clickhouse=clickhouse)
        units, unrecorded = await move.copy_all(
            cells,
            the,
            pg_tables if postgres else [],
            ch_tables if clickhouse else [],
            fmt,
            _THREADS,
        )
        # No later pass copies a unit left unrecorded, and a sealed C1 changes none.
        if unrecorded:
            raise Blocked(
                f"the source changed rows of {the.org!r} during the copy again ({unrecorded} "
                "units left unrecorded): run `recover` again"
            )
    info = await directory.call("GET", f"/{the.move_id}/org")
    await apply.write_registry(cells, the, info["org_row"])
    await apply.raise_task_seq(cells, the.org)
    return units


async def recover(cells: move.Cells, directory: move.Directory, org: str) -> dict[str, Any]:
    checked = await directory.check(org, str(cells.source.cell), str(settings.cell))
    await move.check_stores(cells, checked)
    found = checked["move"]
    if found is None:
        raise Refused(f"org {org!r} has no unfinished move")
    if (found["from_cell"], found["to_cell"]) != (cells.source.cell, settings.cell):
        raise Refused(f"move {found['move_id']} of {org!r} is not from the source to here")
    if not found["stopped"]:
        raise Refused(f"no restore stopped move {found['move_id']}: run {_STEPS[found['state']]}")
    check_recorded(found)
    lacks = lacking(found) if found["state"] in ("flipping", "flipped") else {}
    if lacks and found["removing_at"]:
        raise Blocked(restore_again(found, lacks))
    owner = move.new_owner("recover")
    taken = await move.claim(cells, directory, found, owner)
    result: dict[str, Any] = {"org": org, "move_id": taken["move_id"], "owner": owner["owner"]}
    if taken["state"] in ("open", "aborted"):
        await move.end_before_flip(cells, directory, taken, owner)
        await directory.call(
            "POST", f"/{taken['move_id']}/recovered", {"owner": owner["owner"], "copied": []}
        )
        await directory.call("POST", f"/{taken['move_id']}/release", {"owner": owner["owner"]})
        return {**result, "state": "aborted"}
    the = cell_move_copy.Move(taken["move_id"], owner["owner"], org)
    # A restore of either cell may bring back its tables without the move's fence.
    await move.put_fences(cells)
    # Removal that finished at C1 left nothing there for `recover` to seal or move.
    removed = await _removed_at_source(cells, taken)
    await _take_rows(cells, the, source=not removed)
    # C2's row `held` under the move: the switch committed after every step before it, a
    # copy again's included, so a rerun copies nothing again.
    if not await _held(cells, the):
        result["copied_again"] = sorted(lacks)
        result["units"] = await _before_switch(cells, directory, the, lacks)
    switched = await apply.switch(cells, the, frm=("sealed", "incoming"))
    await cell_move_content.take_over(cells, org)
    await apply.move_in(cells, the)
    if taken["state"] == "flipping":
        await directory.call("POST", f"/{the.move_id}/flipped", {"owner": the.owner})
    if not removed:
        info = await directory.call("GET", f"/{the.move_id}/org")
        await apply.moved(cells, the, info["peer_host"], frm=("sealed", "moved"))
    await directory.call(
        "POST", f"/{the.move_id}/recovered", {"owner": the.owner, "copied": sorted(lacks)}
    )
    return {**result, "switched": switched, "state": "flipped"}

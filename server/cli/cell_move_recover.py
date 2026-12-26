"""`loom cell move recover`: end a move that a restore of either cell stopped
(docs/architecture/cells.md, "Restoring a cell a move names"). `loom cell restore` at a
cell a move names writes a restore's owner on the router's move and seals the org's row at
that cell under it; no command of the move but `recover` and `status` goes on from there.

`recover` takes the move over and ends it by its state at the router:

- **`open` or `aborted`:** C1 stays the authority, and the move ends as `abort` ends it:
  C2 emptied of the org, C2's row `moved` naming C1, C1's constraints dropped and its row
  `held`.
- **`flipping` or `flipped`:** C2 is or becomes the authority. C1 holds every write it
  acknowledged under its sealed row until removal starts. The latest restore of C2 the
  move records says whether C2's stores still hold the move's copy: its Postgres held 9c's
  commit when the org's row came back `held` under the move, and its ClickHouse when the
  restored point lies an hour or more past the flip. If not, `recover` copies the org
  from C1 again, whole, as precopy's first pass does: C1 has taken no write of it since
  its seal. Then C2's row turns `held`, the router moves the placement and C1's row turns
  `moved`; the move goes on to `backed-up` and `remove`. Once removal has started C1's
  copy is no longer whole, and `recover` stops (exit 5), naming the backup C2 must be
  restored from.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any

from server.cli import cell_move as move
from server.cli import cell_move_apply as apply
from server.cli import cell_move_copy as copy
from server.core import org_move
from server.router.moves import BACKUP_AFTER_FLIP_S, RESTORE
from server.settings import settings

Refused, Blocked = move.Refused, move.Blocked


def _stopped(found: dict[str, Any]) -> bool:
    kinds = {o: held.get("kind") for o, held in found["owners"].items()}
    return any(kinds.get(o) == RESTORE for o in (found["owner"], *found["unwaited"]))


def flip_time(found: dict[str, Any]) -> datetime:
    """T: the flip's time once the placement moved, else the start of `flipping` (9a),
    which comes after the last pass."""
    return datetime.fromisoformat(found["flipped_at"] or found["state_at"])


def target_lacks(found: dict[str, Any]) -> str:
    """Why C2's stores may lack the move's copy, by the latest restore of C2 the move
    records; '' when C2 was not restored past the flip or holds the copy."""
    restores = [r for r in found["restores"] if r["cell"] == found["to_cell"]]
    if not restores:
        return ""
    last = restores[-1]
    after = flip_time(found) + timedelta(seconds=BACKUP_AFTER_FLIP_S)
    why = []
    row = last["row"] or {}
    if (row.get("state"), row.get("move_id")) != (org_move.HELD, found["move_id"]):
        why.append(
            f"its Postgres came back with the org's row {row.get('state') or 'absent'}, "
            "before the flip's switch committed there"
        )
    point = last["clickhouse_point"]
    if point is None or datetime.fromisoformat(point) < after:
        why.append(f"its ClickHouse point {point or '(not given)'} is before {after.isoformat()}")
    if not why:
        return ""
    backup = found["backups"] or {}
    recorded = (
        f" (the backup `backed-up` recorded, Postgres {backup['postgres_backup']}, passes)"
        if backup
        else ""
    )
    return (
        f"this cell's restored stores may lack the move's copy: {'; '.join(why)}, and the "
        "source's removal has started: restore this cell from backups that started at or "
        f"after {after.isoformat()}{recorded}, run `loom cell restore` with their points, "
        "then `recover` again"
    )


async def _take_rows(cells: move.Cells, the: copy.Move) -> None:
    """The recover's owner on both rows of the org under the move: C2's `sealed` (a
    restore's), `incoming` or `held`, C1's `sealed` or `moved`."""
    for conn, states in (
        (cells.target_pg, ["sealed", "incoming", "held"]),
        (cells.source_pg, ["sealed", "moved"]),
    ):
        await move._write_tenancy(
            conn,
            "UPDATE loom.tenancy SET owner = $3, change_seq = $1 WHERE org = $2 "
            "AND move_id = $4 AND state = ANY($5::text[])",
            the.org,
            the.owner,
            the.move_id,
            states,
        )


async def _copy_again(cells: move.Cells, directory: move.Directory, the: copy.Move) -> int:
    """C2's copy of the org made again from C1, whole, with 9a and 9b after it: C2's row
    `incoming` under the move, its unit records of the move deleted so the first pass
    clears C2, every unit copied, then the registry row and the task stamps."""
    status = await move._write_tenancy(
        cells.target_pg,
        "UPDATE loom.tenancy SET state = 'incoming', change_seq = $1 WHERE org = $2 "
        "AND move_id = $3 AND owner = $4 AND state IN ('sealed', 'incoming')",
        the.org,
        the.move_id,
        the.owner,
    )
    if status != "UPDATE 1":
        raise Blocked(f"this cell's row of {the.org!r} is not sealed under the move")
    async with cells.target_pg.transaction():
        await copy.as_move(cells.target_pg, the)
        await cells.target_pg.execute(
            "DELETE FROM loom.cell_move_units WHERE org = $1 AND move_id = $2",
            the.org,
            the.move_id,
        )
    limits = apply.Limits(max_window=0.0, drain_timeout=0.0, wait=0.0)
    run = await apply._prepare(cells, directory, the, limits)
    units = await move.copy_all(
        cells, the, [*run.pg_tables, *run.pg_window], [*run.ch_tables, *run.ch_window], run.fmt
    )
    info = await directory.call("GET", f"/{the.move_id}/org")
    await apply.write_registry(run, info["org_row"])
    await apply._raise_task_seq(run)
    return units


async def recover(cells: move.Cells, directory: move.Directory, org: str) -> dict[str, Any]:
    found = await directory.unfinished(org) or await directory.aborted(org)
    if found is None:
        raise Refused(f"org {org!r} has no unfinished move")
    if (found["from_cell"], found["to_cell"]) != (cells.source.cell, settings.cell):
        raise Refused(f"move {found['move_id']} of {org!r} is not from the source to here")
    if not _stopped(found):
        raise Refused(
            f"no restore stopped move {found['move_id']}: run `apply`, `abort` or `remove`"
        )
    lacks = target_lacks(found) if found["state"] in ("flipping", "flipped") else ""
    if lacks and found["removing_at"]:
        raise Blocked(lacks)
    owner = move.new_owner("recover")
    taken = await move.claim(cells, directory, found, owner)
    result: dict[str, Any] = {"org": org, "move_id": taken["move_id"], "owner": owner["owner"]}
    if taken["state"] in ("open", "aborted"):
        ended = await move.end_before_flip(cells, directory, taken, owner)
        return {**result, "state": ended["state"]}
    the = copy.Move(taken["move_id"], owner["owner"], org)
    await _take_rows(cells, the)
    if lacks:
        result["units"] = await _copy_again(cells, directory, the)
    switched = await apply.switch(cells, the, frm=("sealed", "incoming"))
    await apply.move_in(cells, the)
    if taken["state"] == "flipping":
        await directory.call("POST", f"/{the.move_id}/flipped", {"owner": the.owner})
    info = await directory.call("GET", f"/{the.move_id}/org")
    await apply.moved(cells, the, info["peer_host"], frm=("sealed", "moved"))
    return {**result, "switched": switched, "state": "flipped"}

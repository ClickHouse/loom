"""What `loom cell restore` settles of org moves (docs/architecture/cells.md, "Restoring a
cell a move names"). A restored store comes back with the tenancy rows, move records and
constraints of its backup's time, which may name a move that has ended since or one still
running.

- **A move names the cell** (`stop`): the restore writes a restore's owner on the router's
  move, which stops every command of the move but `recover`, seals the org's row here
  under the move and that owner, and records what it found (the row as it came back, the
  restored points) on the move, which `recover` judges by.
- **No move names the cell** (`Settle`): every move the cell took part in has ended, so
  each org's row follows its placement: `held` where the org is placed here, `moved` (to
  the cell it is placed on) elsewhere, with removal's deletes run here. A restore to a
  point before an hour past the flip of the last move that brought an org here is
  refused unless `--accept-loss` names the org: such a backup may lack the move's copy.

Then the constraints and move records of every move but a stopped one are deleted.
"""

from __future__ import annotations

import secrets
from datetime import datetime
from typing import Any

from server.cli import cell_move as move
from server.cli import cell_move_copy as copy
from server.cli import cell_move_fence as fence
from server.cli import cell_move_remove as remove
from server.cli.cell_restore_pg import NotRestored
from server.core import ch_names
from server.router.moves import RESTORE, SETTLED_MAX
from server.settings import settings

_ROW = "SELECT state, move_id, owner FROM loom.tenancy WHERE org = $1"
# The rows a finished move may leave other than `held`, or a move's columns on any row.
_MOVING = (
    "SELECT org, state, move_id, source_residue FROM loom.tenancy WHERE state <> 'held' "
    "OR move_id IS NOT NULL OR source_residue ORDER BY org"
)
_MOVE_TABLES = ("cell_move_units", "cell_move_dirty", "cell_move_claimed", "cell_move_objects")
_DROP_S = 300.0  # not a setting: one statement's bound per server


def recover_hint(org: str) -> str:
    return (
        f"a move of org {org!r} names this cell: its row here is sealed until `loom cell "
        f"move recover --org {org}` ends the move"
    )


def cell_store(conn: Any, ch: Any) -> remove.Store:
    databases = {
        ch_names.SCHEMA: ch_names.database(),
        ch_names.TELEMETRY: ch_names.telemetry_database(),
    }
    return remove.Store(conn, ch, databases, str(settings.ch_cluster or ""))


async def stop(
    conn: Any, directory: move.Directory, cell: str, points: dict[str, str | None]
) -> dict[str, Any] | None:
    """Stop the move that names `cell`, if one does, and seal its org's row here under a
    restore's owner; the move's org and id, or None when no move names the cell."""
    owner = move.new_owner(RESTORE)
    found = (await directory.call("POST", "/recovery", {"cell": cell, "owner": owner}))["move"]
    if found is None:
        return None
    org, move_id = found["org"], found["move_id"]
    row = await conn.fetchrow(_ROW, org)
    # A rerun finds the row sealed under an earlier restore's owner: what that restore
    # recorded stands.
    rerun = (
        row is not None
        and (row["state"], row["move_id"]) == ("sealed", move_id)
        and found["owners"].get(row["owner"], {}).get("kind") == RESTORE
    )
    peer = found["to_cell"] if cell == found["from_cell"] else found["from_cell"]
    await move._write_tenancy(
        conn,
        "INSERT INTO loom.tenancy (org, state, move_id, owner, peer_cell, change_seq) "
        "VALUES ($2, 'sealed', $3, $4, $5, $1) ON CONFLICT (org) DO UPDATE SET "
        "state = 'sealed', move_id = $3, owner = $4, peer_cell = $5, change_seq = $1, "
        "state_at = now()",
        org,
        move_id,
        owner["owner"],
        peer,
    )
    if not rerun:
        came_back = None if row is None else {"state": row["state"], "move_id": row["move_id"]}
        await directory.call(
            "POST",
            f"/{move_id}/restored",
            {"owner": owner["owner"], "cell": cell, "row": came_back, **points},
        )
    return {"org": org, "move_id": move_id, "state": found["state"]}


def _earliest(points: dict[str, str | None]) -> datetime | None:
    given = [datetime.fromisoformat(p) for p in points.values() if p is not None]
    return min(given, default=None)


async def check_arrivals(
    directory: move.Directory, cell: str, points: dict[str, str | None], accepted: set[str]
) -> list[str]:
    """Refuse a restore whose stores may lack the copy a finished move left here: an org
    placed here whose last move brought it here less than an hour before the earliest
    restored point, or at any time when no point is given. Returns the orgs whose loss
    `--accept-loss` accepted."""
    before = _earliest(points)
    found = await directory.call("POST", "/arrivals", {"cell": cell, "before": points_iso(before)})
    late = [a for a in found["arrivals"] if a["org"] not in accepted]
    if late:
        named = ", ".join(f"{a['org']!r} (restore to {a['safe_from']} or later)" for a in late[:5])
        given = (
            "the restored points are" if before is not None else "no restored point is given and"
        )
        raise NotRestored(
            f"{given} before an hour past the flip that moved an org here: {named}. Restore "
            "from later backups, give the stores' points (--postgres-point, "
            "--clickhouse-point), or name each org whose writes since its move you accept to "
            "lose (--accept-loss)"
        )
    return sorted(a["org"] for a in found["arrivals"] if a["org"] in accepted)


def points_iso(value: datetime | None) -> str | None:
    return value.isoformat() if value is not None else None


class Settle:
    """The tenancy rows a restore no move names settles by placement, and the leftovers of
    ended moves, at this cell."""

    def __init__(self, conn: Any, ch: Any, directory: move.Directory, stopped: str | None):
        self.store = cell_store(conn, ch)
        self.directory = directory
        self.stopped = stopped
        self.held = 0
        self.moved: list[str] = []

    async def placements(self, orgs: list[str]) -> dict[str, str | None]:
        out: dict[str, str | None] = {}
        for i in range(0, len(orgs), SETTLED_MAX):
            batch = orgs[i : i + SETTLED_MAX]
            out.update((await self.directory.call("POST", "/placed", {"orgs": batch}))["orgs"])
        return out

    async def rows(self, extra: list[str]) -> None:
        """Settle `extra`, the orgs with a row here the directory does not place here, and
        every row a move left: `held` where placed here, `moved` and emptied elsewhere; an
        org placed nowhere refuses, as before moves."""
        conn = self.store.pg
        moving = {str(r["org"]): r for r in await conn.fetch(_MOVING)}
        orgs = sorted((set(extra) | set(moving)) - {self.stopped})
        placed = await self.placements(orgs)
        for org in orgs:
            cell = placed.get(org)
            if cell is None:
                raise NotRestored(
                    f"local tenancy {org!r} is absent from this cell's permanent placements"
                )
            if cell == settings.cell:
                await self._held(org)
                continue
            r = moving.get(org)
            if r is not None and r["state"] == "moved" and r["move_id"] is None:
                continue  # removal ran here before the backup
            await self._moved(org, cell)

    async def _held(self, org: str) -> None:
        status = await move._write_tenancy(
            self.store.pg,
            "UPDATE loom.tenancy SET state = 'held', move_id = NULL, owner = NULL, "
            "peer_cell = NULL, peer_host = NULL, source_residue = false, change_seq = $1, "
            "state_at = now() WHERE org = $2",
            org,
        )
        self.held += int(status == "UPDATE 1")

    async def _moved(self, org: str, placed: str) -> None:
        """The org's row `moved` to the cell it is placed on, and removal's deletes here,
        under a restore's own move id and owner, which the fence admits."""
        the = copy.Move(secrets.token_hex(16), secrets.token_hex(16), org)
        await move._write_tenancy(
            self.store.pg,
            "UPDATE loom.tenancy SET state = 'moved', move_id = $3, owner = $4, "
            "peer_cell = $5, peer_host = NULL, source_residue = false, change_seq = $1, "
            "state_at = now() WHERE org = $2",
            org,
            the.move_id,
            the.owner,
            placed,
        )

        async def nothing() -> None:
            return None

        await remove.empty(self.store, the, nothing)
        if left := await remove.residue(self.store, org):
            raise NotRestored(f"org {org!r} still has rows here: {'; '.join(left)}")
        await remove.delete_ledger(self.store, the, nothing)
        await move._write_tenancy(
            self.store.pg,
            "UPDATE loom.tenancy SET move_id = NULL, owner = NULL, change_seq = $1 "
            "WHERE org = $2 AND move_id = $3",
            org,
            the.move_id,
        )
        self.moved.append(org)

    async def leftovers(self, keep: str | None) -> list[str]:
        """Drop the constraints and delete the move records of every move but `keep`, a
        stopped move's id; the move id prefixes whose constraints were dropped."""
        side = await fence.side(self.store.ch, self.store.cluster)
        databases = list(self.store.databases.values())
        shown = await fence.moves_shown(side, databases)
        dropped = sorted(m for m in shown if keep is None or not keep.startswith(m))
        for prefix in dropped:
            await fence.drop(side, databases, prefix, _DROP_S)
        conn = self.store.pg
        for table in _MOVE_TABLES:
            await conn.execute(f"DELETE FROM loom.{table} WHERE move_id IS DISTINCT FROM $1", keep)
        return dropped

"""What `loom cell restore` settles of org moves (docs/architecture/cells.md, "Restoring a
cell a move names"). A restored store comes back with the tenancy rows, move records and
constraints of its backup's time, which may name a move that has ended since or one still
running.

- **A move names the cell** (`stop`): the restore writes a restore's owner on the router's
  move, which stops every command of the move but `recover`, records what it found (the
  row as it came back, the points of the stores it restored) on the move, which `recover`
  judges by, and then seals the org's row here under the move and that owner. A store
  given no point is one the restore did not restore.
- **No move names the cell** (`Settle`): every move the cell took part in has ended, so
  each org's row follows its placement: `held` where the org is placed here, and `moved`
  (to the cell it is placed on, naming the org's host there) elsewhere, where the
  directory records an ended move that took the org from this cell, with removal's
  deletes run here unless the row came back as that move's end left it and the restored
  ClickHouse backup started an hour or more after it (`Settle.emptied`); any other row of
  an org placed elsewhere refuses. A restore to a point before an hour past the last W
  (the flip, or a later copy again) of the move that brought an org here is refused unless
  `--accept-loss` names the org: such a backup may lack the move's copy.

Then the constraints and move records of every move but a stopped one are deleted, and with
no move stopped the move's fence is dropped.
"""

from __future__ import annotations

import secrets
from datetime import datetime, timedelta
from typing import Any

from server.cli import cell_move as move
from server.cli import cell_move_copy
from server.cli import cell_move_fence as fence
from server.cli import cell_move_remove as remove
from server.cli.cell_restore_pg import NotRestored
from server.core import cell_triggers, ch_names
from server.router.moves import BACKUP_AFTER_FLIP_S, RESTORE, SETTLED_MAX
from server.settings import settings

# The rows a finished move may leave other than `held`, or a move's columns on any row.
_MOVING = (
    "SELECT org FROM loom.tenancy WHERE state <> 'held' OR move_id IS NOT NULL "
    "OR source_residue ORDER BY org"
)
# The rows a restore settles, as they came back.
_ROWS = (
    "SELECT org, state, move_id, peer_cell, peer_host, source_residue, state_at "
    "FROM loom.tenancy WHERE org = ANY($1::text[])"
)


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
    """Stop the move that names `cell`, if one does, record what the restore found and
    seal the org's row here under a restore's owner; the move's org and id, or None when
    no move names the cell. The record comes first, so a sealed row always has one: a rerun
    records again, and `recover` reads the row it finds sealed through to the row the
    earlier run found."""
    owner = move.new_owner(RESTORE)
    found = (await directory.call("POST", "/recovery", {"cell": cell, "owner": owner}))["move"]
    if found is None:
        return None
    org, move_id = found["org"], found["move_id"]
    if all(p is None for p in points.values()):
        raise NotRestored(
            f"a move of org {org!r} names this cell: give the point of each store the restore "
            "restored (--postgres-point, --clickhouse-point), then run it again"
        )
    row = await conn.fetchrow(remove.ROW, org)
    came_back = None
    if row is not None:
        came_back = {"state": row["state"], "move_id": row["move_id"], "owner": row["owner"]}
    await directory.call(
        "POST",
        f"/{move_id}/restored",
        {"owner": owner["owner"], "cell": cell, "row": came_back, **points},
    )
    peer = found["to_cell"] if cell == found["from_cell"] else found["from_cell"]
    await move.write_tenancy(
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
    ended moves, at this cell, given the points of the stores the restore restored."""

    def __init__(
        self,
        conn: Any,
        ch: Any,
        directory: move.Directory,
        stopped: str | None,
        points: dict[str, str | None],
    ):
        self.store = cell_store(conn, ch)
        self.directory = directory
        self.stopped = stopped
        self.points = points
        self.held = 0
        self.moved: list[str] = []

    async def placements(self, orgs: list[str]) -> dict[str, dict[str, Any]]:
        out: dict[str, dict[str, Any]] = {}
        for i in range(0, len(orgs), SETTLED_MAX):
            body = {"cell": settings.cell, "orgs": orgs[i : i + SETTLED_MAX]}
            out.update((await self.directory.call("POST", "/placed", body))["orgs"])
        return out

    async def rows(self, extra: list[str]) -> None:
        """Settle `extra`, the orgs with a row here the directory does not place here, and
        every row a move left: `held` where placed here, `moved` and emptied elsewhere
        where an ended move took the org from this cell. An org placed nowhere, or
        elsewhere with no such move, refuses."""
        conn = self.store.pg
        moving = {str(r["org"]) for r in await conn.fetch(_MOVING)}
        orgs = sorted((set(extra) | moving) - {self.stopped})
        placed = await self.placements(orgs)
        came_back = {str(r["org"]): r for r in await conn.fetch(_ROWS, orgs)}
        for org in orgs:
            cell, left = placed[org]["cell"], placed[org]["left"]
            if cell is None:
                raise NotRestored(
                    f"local tenancy {org!r} is absent from this cell's permanent placements"
                )
            if cell != settings.cell and not left:
                raise NotRestored(
                    f"local tenancy {org!r} is placed on {cell!r}, and the directory records "
                    "no ended move that took it from this cell"
                )
            if cell == settings.cell:
                await self._held(org)
            elif self.emptied(came_back[org], placed[org]["last_opened"]):
                await self._peer(came_back[org], cell, placed[org]["host"])
            else:
                await self._moved(org, cell, placed[org]["host"])

    def emptied(self, row: Any, last_opened: str | None) -> bool:
        """Whether the cell holds none of the org's rows, so removal's deletes need not run
        again. Postgres holds none when the row came back `moved` with no move, as removal
        leaves it, from a change an hour or more past the open of the org's last ended move
        that named this cell (`last_opened`, from the router, which no restore reaches): the
        row is that move's end, and no later move put the org's rows here. ClickHouse holds
        none when restored from a backup that started an hour or more after that change.
        The hour is the margin between the router's, the cell's and a backup host's clocks.
        Any other row is emptied again: a row from before a later move into this cell does
        not show the rows that move copied, a ClickHouse backup older than the change brings
        back rows removal deleted, and a restore given no ClickHouse point gives nothing to
        judge that store by."""
        if (row["state"], row["move_id"], row["source_residue"]) != ("moved", None, False):
            return False
        ch_point = self.points.get("clickhouse_point")
        if ch_point is None or last_opened is None:
            return False
        margin = timedelta(seconds=BACKUP_AFTER_FLIP_S)
        changed: datetime = row["state_at"]
        return (
            changed >= datetime.fromisoformat(last_opened) + margin
            and datetime.fromisoformat(ch_point) >= changed + margin
        )

    async def _held(self, org: str) -> None:
        status = await move.write_tenancy(
            self.store.pg,
            "UPDATE loom.tenancy SET state = 'held', move_id = NULL, owner = NULL, "
            "peer_cell = NULL, peer_host = NULL, source_residue = false, change_seq = $1, "
            "state_at = now() WHERE org = $2",
            org,
        )
        self.held += int(status == "UPDATE 1")

    async def _peer(self, row: Any, placed: str, host: str) -> None:
        """An emptied row's peer as the org's placement names it, its other columns kept."""
        if (row["peer_cell"], row["peer_host"]) == (placed, host):
            return
        await move.write_tenancy(
            self.store.pg,
            "UPDATE loom.tenancy SET peer_cell = $3, peer_host = $4, change_seq = $1 "
            "WHERE org = $2",
            row["org"],
            placed,
            host,
        )

    async def _moved(self, org: str, placed: str, host: str) -> None:
        """The org's row `moved` to the cell it is placed on, naming its host there, and
        removal's deletes here, under a restore's own move id and owner, which the fence
        admits; the row's last change, clearing them, comes after every delete."""
        the = cell_move_copy.Move(secrets.token_hex(16), secrets.token_hex(16), org)
        await move.write_tenancy(
            self.store.pg,
            "UPDATE loom.tenancy SET state = 'moved', move_id = $3, owner = $4, "
            "peer_cell = $5, peer_host = $6, source_residue = false, change_seq = $1, "
            "state_at = now() WHERE org = $2",
            org,
            the.move_id,
            the.owner,
            placed,
            host,
        )

        async def nothing() -> None:
            return None

        await remove.empty(self.store, the, nothing)
        if left := await remove.residue(self.store, org):
            raise NotRestored(f"org {org!r} still has rows here: {'; '.join(left)}")
        await remove.delete_ledger(self.store, the, nothing)
        await move.write_tenancy(
            self.store.pg,
            "UPDATE loom.tenancy SET move_id = NULL, owner = NULL, change_seq = $1, "
            "state_at = now() WHERE org = $2 AND move_id = $3",
            org,
            the.move_id,
        )
        self.moved.append(org)

    async def leftovers(self, keep: str | None) -> list[str]:
        """Drop the constraints and delete the move records of every move but `keep`, a
        stopped move's id, and with no move stopped the move's fence that a backup taken
        during a move brings back; the move id prefixes whose constraints were dropped."""
        side = await fence.side(self.store.ch, self.store.cluster)
        databases = list(self.store.databases.values())
        shown = await fence.moves_shown(side, databases)
        dropped = sorted(m for m in shown if keep is None or not keep.startswith(m))
        for prefix in dropped:
            await fence.drop(side, databases, prefix, fence.DROP_S)
        conn = self.store.pg
        for table in remove.MOVE_TABLES:
            await conn.execute(f"DELETE FROM loom.{table} WHERE move_id IS DISTINCT FROM $1", keep)
        if keep is None and (left := await cell_triggers.drop_fence(conn)):
            raise RuntimeError(
                f"the move's fence is still on {', '.join(left)}: run the restore again"
            )
        return dropped

"""An org's moves between cells, as the router's directory records them
(docs/architecture/cells.md, "Moving an org"). `loom cell move` opens a move with the
operator credential and every later step of the move is a compare-and-set on its row's
state and owner, so two runs that race fail at the step where they meet.

The open takes X's name lock, its directory row's lock and both cells' row locks (in name
order), refuses unless X is placed on the source and active, neither cell takes part in
another unfinished move (`move_cells`) and the target has room under its quota, then writes
the move `open`, both `move_cells` rows and one more org in the target's `placed`, so no
create can fill the target before the flip, which cannot be refused. `check` names the
same refusals, so `loom cell move plan` refuses what the open would. An abort before the
flip writes the move `aborted` and takes that org back; a later call frees `move_cells`.
"""

from __future__ import annotations

import re
import secrets
from dataclasses import dataclass, field
from typing import Any

from server.core import cell as cell_state
from server.core import org_names
from server.core.listed_names import quoted_name
from server.core.provider_process import PARTICIPANT_TAG
from server.router import directory
from server.router.directory import ACTIVE
from server.settings import settings

OPEN, FLIPPING, FLIPPED, DONE, ABORTED, REVERSED = (
    "open",
    "flipping",
    "flipped",
    "done",
    "aborted",
    "reversed",
)
# A move that has not ended: org.delete refuses its org, and the cells it names take part in
# no other move.
UNFINISHED = (OPEN, FLIPPING, FLIPPED)
# The kinds of owner a move's row records (docs/architecture/cells.md, "Moving an org").
OWNER_KINDS = ("run", "abort")
_ID = re.compile(r"^[0-9a-f]{32}$")
# The most moves one list answers, the newest.
LIST_MAX = 1000  # not a setting: one org moves a handful of times

_COLUMNS = "move_id, org, from_cell, to_cell, state, owner, owners, unwaited, opened_at, state_at"
_MOVE = f"SELECT {_COLUMNS} FROM loom_router.moves"


class MoveRefused(directory.Refusal):
    """A move step the directory refuses as it stands: 409 with `reason`, writing
    nothing."""


class NoSuchMove(directory.Refusal):
    """The directory holds no move with that id."""


@dataclass(frozen=True)
class Move:
    """A move's row as the operator routes answer it."""

    move_id: str
    org: str
    from_cell: str
    to_cell: str
    state: str
    owner: str
    owners: dict[str, Any] = field(default_factory=dict)
    unwaited: tuple[str, ...] = ()
    opened_at: str = ""
    state_at: str = ""

    def answer(self) -> dict[str, Any]:
        return {
            "move_id": self.move_id,
            "org": self.org,
            "from_cell": self.from_cell,
            "to_cell": self.to_cell,
            "state": self.state,
            "owner": self.owner,
            "owners": self.owners,
            "unwaited": list(self.unwaited),
            "opened_at": self.opened_at,
            "state_at": self.state_at,
        }


def _move(row: Any) -> Move:
    return Move(
        move_id=str(row["move_id"]),
        org=str(row["org"]),
        from_cell=str(row["from_cell"]),
        to_cell=str(row["to_cell"]),
        state=str(row["state"]),
        owner=str(row["owner"]),
        owners=dict(row["owners"]),
        unwaited=tuple(row["unwaited"]),
        opened_at=row["opened_at"].isoformat(),
        state_at=row["state_at"].isoformat(),
    )


@dataclass(frozen=True)
class Owner:
    """A run that claims a move: its id (a random UUID's hex), its kind and the
    participant tag its sessions carry, which a takeover ends them by."""

    owner: str
    kind: str
    process: str

    def problem(self) -> str:
        if not _ID.fullmatch(self.owner):
            return "owner is 32 lower-case hex digits"
        if self.kind not in OWNER_KINDS:
            return f"owner kind is one of {', '.join(OWNER_KINDS)}"
        # A takeover kills every statement whose user agent contains it: a shorter value
        # would match other processes' statements.
        if not PARTICIPANT_TAG.fullmatch(self.process):
            return "owner process is a participant tag: loom-participant/ and 32 hex digits"
        return ""

    def record(self) -> dict[str, Any]:
        return {self.owner: {"kind": self.kind, "process": self.process}}


async def _audit(conn: Any, action: str, detail: dict[str, Any]) -> None:
    await conn.execute(
        "INSERT INTO loom_router.audit (actor, action, detail) VALUES ('operator', $1, $2)",
        action,
        detail,
    )


async def _locked_cells(conn: Any, names: list[str]) -> dict[str, Any]:
    """Both cells' rows, locked in name order as every holder of two takes them."""
    rows = await conn.fetch(
        "SELECT cell, state, closed, placements_max, placed FROM loom_router.cells "
        "WHERE cell = ANY($1::text[]) ORDER BY cell FOR UPDATE",
        sorted(names),
    )
    return {str(r["cell"]): r for r in rows}


def _open_refusal(
    org: str, from_cell: str, to_cell: str, placed_on: str | None, directory_state: str | None
) -> str:
    if from_cell == to_cell:
        return "a move names two different cells"
    if placed_on is None:
        return f"org {quoted_name(org)} is placed on no cell"
    if placed_on != from_cell:
        return f"org {quoted_name(org)} is placed on cell {placed_on!r}, not {from_cell!r}"
    if directory_state is None:
        return f"org {quoted_name(org)} has no directory row: it moves once it is registered"
    if directory_state != ACTIVE:
        return f"org {quoted_name(org)} is {directory_state}: only an active org moves"
    return ""


# The cells' rows that take part in a move that has not ended.
_BUSY = (
    "SELECT cell, move_id FROM loom_router.move_cells WHERE cell = ANY($1::text[]) ORDER BY cell"
)


def _busy_refusal(busy: list[Any]) -> str:
    if not busy:
        return ""
    taken = ", ".join(f"{r['cell']!r} (move {r['move_id']})" for r in busy)
    return f"a cell takes part in one move at a time: {taken}"


def _cells_refusal(rows: dict[str, Any], from_cell: str, to_cell: str) -> str:
    for name in (from_cell, to_cell):
        if name not in rows:
            return f"the directory has no cell {name!r}"
        if rows[name]["state"] != "serving":
            return f"cell {name!r} is {rows[name]['state']}: both cells of a move serve"
    target = rows[to_cell]
    if target["closed"]:
        return f"cell {to_cell!r} is closed to new orgs"
    if target["placements_max"] is not None and target["placed"] >= target["placements_max"]:
        return f"cell {to_cell!r} holds its quota of orgs"
    return ""


async def open_move(org: str, from_cell: str, to_cell: str, owner: Owner) -> Move:
    """Open a move of `org` from `from_cell` to `to_cell` under `owner`, audited, or raise
    MoveRefused writing nothing. The target's `placed` counts the org from here on."""
    async with directory.session() as conn, conn.transaction():
        await directory.lock_names(conn, [org])
        placed_on = await conn.fetchval(
            "SELECT cell FROM loom_router.placements WHERE org = $1", org
        )
        directory_state = await conn.fetchval(
            "SELECT state FROM loom_router.org_directory WHERE org = $1 FOR UPDATE", org
        )
        if reason := _open_refusal(org, from_cell, to_cell, placed_on, directory_state):
            raise MoveRefused(reason)
        rows = await _locked_cells(conn, [from_cell, to_cell])
        busy = await conn.fetch(_BUSY, [from_cell, to_cell])
        if reason := _cells_refusal(rows, from_cell, to_cell) or _busy_refusal(busy):
            raise MoveRefused(reason)
        move_id = secrets.token_hex(16)
        row = await conn.fetchrow(
            "INSERT INTO loom_router.moves (move_id, org, from_cell, to_cell, state, owner, "
            f"owners) VALUES ($1, $2, $3, $4, 'open', $5, $6::jsonb) RETURNING {_COLUMNS}",
            move_id,
            org,
            from_cell,
            to_cell,
            owner.owner,
            owner.record(),
        )
        await conn.execute(
            "INSERT INTO loom_router.move_cells (cell, move_id) SELECT unnest($1::text[]), $2",
            [from_cell, to_cell],
            move_id,
        )
        await conn.execute(
            "UPDATE loom_router.cells SET placed = placed + 1, updated_at = now() WHERE cell = $1",
            to_cell,
        )
        await _audit(
            conn,
            "move_open",
            {
                "move_id": move_id,
                "org": org,
                "from": from_cell,
                "to": to_cell,
                "owner": owner.owner,
                "kind": owner.kind,
            },
        )
        return _move(row)


async def read(move_id: str) -> Move:
    async with directory.session() as conn:
        row = await conn.fetchrow(f"{_MOVE} WHERE move_id = $1", move_id)
    if row is None:
        raise NoSuchMove(f"the directory holds no move {move_id!r}")
    return _move(row)


async def moves_of(org: str | None) -> list[Move]:
    """`org`'s moves (every org's when None), newest first and at most `LIST_MAX`: what
    `loom cell move status` reads."""
    clause, args = (" WHERE org = $1", [org]) if org is not None else ("", [])
    async with directory.session() as conn:
        rows = await conn.fetch(
            f"{_MOVE}{clause} ORDER BY opened_at DESC, move_id LIMIT {LIST_MAX}", *args
        )
    return [_move(r) for r in rows]


async def check(org: str, from_cell: str, to_cell: str) -> dict[str, Any]:
    """What a move of `org` from `from_cell` to `to_cell` finds in the directory, read in
    one snapshot: the org's directory state and its cell (None where there is none), each
    named cell's state and the deployment id its stores record, the org's move that has
    not ended (`unfinished`), and while it has none, what `open_move` would refuse now
    (`refusal`, '' for nothing). `loom cell move` judges each of its runs by it."""
    async with (
        directory.session() as conn,
        conn.transaction(isolation="repeatable_read", readonly=True),
    ):
        state = await conn.fetchval(
            "SELECT state FROM loom_router.org_directory WHERE org = $1", org
        )
        placed_on = await conn.fetchval(
            "SELECT cell FROM loom_router.placements WHERE org = $1", org
        )
        cells = await conn.fetch(
            "SELECT cell, state, closed, placements_max, placed, deployment_id "
            "FROM loom_router.cells WHERE cell = ANY($1::text[]) ORDER BY cell",
            [from_cell, to_cell],
        )
        busy = await conn.fetch(_BUSY, [from_cell, to_cell])
        move = await unfinished(conn, org)
    rows = {str(r["cell"]): r for r in cells}
    refusal = ""
    if move is None:
        refusal = (
            _open_refusal(org, from_cell, to_cell, placed_on, state)
            or _cells_refusal(rows, from_cell, to_cell)
            or _busy_refusal(busy)
        )
    return {
        "org": org,
        "state": state,
        "cell": placed_on,
        "cells": {
            name: {"state": r["state"], "deployment_id": r["deployment_id"]}
            for name, r in rows.items()
        },
        "move": move.answer() if move is not None else None,
        "refusal": refusal,
    }


async def _for_change(conn: Any, move_id: str, expected_owner: str) -> Any:
    """The move's row, locked, once it names `expected_owner`; else MoveRefused."""
    row = await conn.fetchrow(f"{_MOVE} WHERE move_id = $1 FOR UPDATE", move_id)
    if row is None:
        raise NoSuchMove(f"the directory holds no move {move_id!r}")
    if row["owner"] != expected_owner:
        raise MoveRefused(
            f"move {move_id} is owned by {row['owner']}, not {expected_owner}: another run "
            "took it over; read it again"
        )
    return row


async def take_over(move_id: str, expected_owner: str, owner: Owner) -> Move:
    """Replace the move's owner `expected_owner` by `owner`, listing the replaced one as
    unwaited until the new owner has outlasted its statements (`waited`). An unfinished
    move alone changes owner, and an abort's owner is never replaced by a run's."""
    async with directory.session() as conn, conn.transaction():
        row = await _for_change(conn, move_id, expected_owner)
        if row["state"] not in (*UNFINISHED, ABORTED):
            raise MoveRefused(f"move {move_id} is {row['state']}: nothing takes it over")
        owners = _move(row).owners
        if row["state"] == ABORTED and owner.kind != "abort":
            raise MoveRefused(f"move {move_id} is aborted: only an abort finishes it")
        if owners.get(expected_owner, {}).get("kind") == "abort" and owner.kind != "abort":
            raise MoveRefused(f"move {move_id} is being aborted: run `loom cell move abort`")
        if owner.owner == expected_owner:
            return _move(row)
        unwaited = [o for o in row["unwaited"] if o != owner.owner]
        if expected_owner not in unwaited:
            unwaited.append(expected_owner)
        changed = await conn.fetchrow(
            "UPDATE loom_router.moves SET owner = $2, owners = owners || $3::jsonb, "
            f"unwaited = $4 WHERE move_id = $1 RETURNING {_COLUMNS}",
            move_id,
            owner.owner,
            owner.record(),
            unwaited,
        )
        await _audit(
            conn,
            "move_owner",
            {"move_id": move_id, "from": expected_owner, "to": owner.owner, "kind": owner.kind},
        )
        return _move(changed)


async def waited(move_id: str, owner: str, handled: list[str]) -> Move:
    """Take `handled`, the owners whose statements `owner` has outlasted, off the list,
    audited; a call that takes none off answers the row as it is."""
    async with directory.session() as conn, conn.transaction():
        row = await _for_change(conn, move_id, owner)
        gone = [o for o in row["unwaited"] if o in handled]
        if not gone:
            return _move(row)
        changed = await conn.fetchrow(
            f"UPDATE loom_router.moves SET unwaited = $2 WHERE move_id = $1 RETURNING {_COLUMNS}",
            move_id,
            [o for o in row["unwaited"] if o not in gone],
        )
        await _audit(conn, "move_waited", {"move_id": move_id, "owner": owner, "waited": gone})
        return _move(changed)


async def _org_row(conn: Any, org: str) -> dict[str, Any]:
    """The org's directory row as the org routes answer it."""
    from server.router import orgs

    return orgs.answer(await conn.fetchrow(f"{orgs.ROWS} WHERE d.org = $1", org))


async def _peer_host(conn: Any, org: str, cell: str) -> str:
    """The host the org is called at once `cell` serves it: its org host
    `<org>.<suffix>` where the cell serves the router's org hosts, else the cell's host."""
    row = await conn.fetchrow(
        "SELECT host, current_fp->'fields'->>'org_host_suffix' AS suffix "
        "FROM loom_router.cells WHERE cell = $1",
        cell,
    )
    suffix = cell_state.normalise_host(settings.org_host_suffix)
    theirs = cell_state.normalise_host(str(row["suffix"] or ""))
    if suffix and theirs == suffix and not org_names.label_refusal(org):
        return f"{org}.{suffix}"
    return str(row["host"])


async def org_of(move_id: str) -> dict[str, Any]:
    """The move's org as the directory holds it (its row as the org routes answer it), and
    the host the org is called at once the move's target serves it."""
    async with directory.session() as conn:
        row = await conn.fetchrow(f"{_MOVE} WHERE move_id = $1", move_id)
        if row is None:
            raise NoSuchMove(f"the directory holds no move {move_id!r}")
        return {
            "org_row": await _org_row(conn, row["org"]),
            "peer_host": await _peer_host(conn, row["org"], row["to_cell"]),
        }


async def flipping(move_id: str, owner: str) -> dict[str, Any]:
    """The flip's first step: an `open` move becomes `flipping` under its run's `owner`,
    only while the org's directory row is `active`, read under the row lock `org.update`
    takes, so a suspension that commits first refuses the flip and one after it is answered
    503 `ORG_MOVING` with a Retry-After until the placement change (`orgs.update`). Answers
    the move, the org's directory row, which the mover writes into the target's `loom.orgs`,
    and the org's host at the target. A move already `flipping` answers the same."""
    async with directory.session() as conn, conn.transaction():
        row = await _for_change(conn, move_id, owner)
        if row["state"] == OPEN:
            if _move(row).owners.get(owner, {}).get("kind") != "run":
                raise MoveRefused(f"move {move_id} is flipped by a run's owner alone")
            state = await conn.fetchval(
                "SELECT state FROM loom_router.org_directory WHERE org = $1 FOR UPDATE",
                row["org"],
            )
            if state != ACTIVE:
                raise MoveRefused(
                    f"org {quoted_name(row['org'])} is {state}: only an active org flips"
                )
            row = await conn.fetchrow(
                "UPDATE loom_router.moves SET state = 'flipping', state_at = now() "
                f"WHERE move_id = $1 RETURNING {_COLUMNS}",
                move_id,
            )
            await _audit(conn, "move_flipping", {"move_id": move_id, "org": row["org"]})
        elif row["state"] != FLIPPING:
            raise MoveRefused(f"move {move_id} is {row['state']}: only an open move flips")
        return {
            "move": _move(row).answer(),
            "org_row": await _org_row(conn, row["org"]),
            "peer_host": await _peer_host(conn, row["org"], row["to_cell"]),
        }


async def flipped(move_id: str, owner: str) -> Move:
    """The flip's last step, once the target serves the org: the org's placement moves to
    the target (appending it to the cells' feed), `placement_moves` records it, the source
    counts the org no more, and the move becomes `flipped`. A move already `flipped`
    answers its row."""
    async with directory.session() as conn, conn.transaction():
        row = await _for_change(conn, move_id, owner)
        if row["state"] == FLIPPED:
            return _move(row)
        if row["state"] != FLIPPING:
            raise MoveRefused(f"move {move_id} is {row['state']}: only a flipping move flips")
        await directory.lock_names(conn, [row["org"]])
        await _locked_cells(conn, [row["from_cell"], row["to_cell"]])
        await conn.execute("SELECT set_config('loom_router.move_owner', $1, true)", owner)
        moved = await conn.execute(
            "UPDATE loom_router.placements SET cell = $3 WHERE org = $1 AND cell = $2",
            row["org"],
            row["from_cell"],
            row["to_cell"],
        )
        if moved != "UPDATE 1":
            raise MoveRefused(
                f"org {quoted_name(row['org'])} is not placed on {row['from_cell']!r}"
            )
        await conn.execute(
            "INSERT INTO loom_router.placement_moves (move_id, org, from_cell, to_cell) "
            "VALUES ($1, $2, $3, $4)",
            move_id,
            row["org"],
            row["from_cell"],
            row["to_cell"],
        )
        await conn.execute(
            "UPDATE loom_router.cells SET placed = placed - 1, updated_at = now() WHERE cell = $1",
            row["from_cell"],
        )
        changed = await conn.fetchrow(
            "UPDATE loom_router.moves SET state = 'flipped', state_at = now() "
            f"WHERE move_id = $1 RETURNING {_COLUMNS}",
            move_id,
        )
        await _audit(
            conn,
            "move_flipped",
            {
                "move_id": move_id,
                "org": row["org"],
                "from": row["from_cell"],
                "to": row["to_cell"],
            },
        )
        return _move(changed)


async def abort(move_id: str, owner: str) -> Move:
    """An `open` or `flipping` move becomes `aborted` under its abort's `owner`, and its
    target counts the org no more; a move already aborted answers its row. The abort
    takes the target's tenancy row before this (`loom cell move abort`), so a flip that
    has not committed there never will. The cells stay taken until `release` frees them,
    once the abort has emptied the target."""
    async with directory.session() as conn, conn.transaction():
        row = await _for_change(conn, move_id, owner)
        if row["state"] == ABORTED:
            return _move(row)
        if row["state"] not in (OPEN, FLIPPING):
            raise MoveRefused(
                f"move {move_id} is {row['state']}: an abort ends only an open or flipping move"
            )
        if _move(row).owners.get(owner, {}).get("kind") != "abort":
            raise MoveRefused(f"move {move_id} is aborted by an abort's owner alone")
        await _locked_cells(conn, [row["from_cell"], row["to_cell"]])
        changed = await conn.fetchrow(
            "UPDATE loom_router.moves SET state = 'aborted', state_at = now() "
            f"WHERE move_id = $1 RETURNING {_COLUMNS}",
            move_id,
        )
        await conn.execute(
            "UPDATE loom_router.cells SET placed = placed - 1, updated_at = now() WHERE cell = $1",
            row["to_cell"],
        )
        await _audit(conn, "move_abort", {"move_id": move_id, "org": row["org"], "owner": owner})
        return _move(changed)


async def release(move_id: str, owner: str) -> Move:
    """Free an aborted move's `move_cells` rows, so either cell can take part in another
    move. A move already freed answers its row."""
    async with directory.session() as conn, conn.transaction():
        row = await _for_change(conn, move_id, owner)
        if row["state"] != ABORTED:
            raise MoveRefused(f"move {move_id} is {row['state']}: only an aborted move frees")
        freed = await conn.execute("DELETE FROM loom_router.move_cells WHERE move_id = $1", move_id)
        if freed != "DELETE 0":
            await _audit(conn, "move_release", {"move_id": move_id, "owner": owner})
        return _move(row)


async def unfinished(conn: Any, org: str) -> Move | None:
    """`org`'s unfinished move, or an aborted one that still holds its cells, read in the
    caller's transaction; None when there is none."""
    row = await conn.fetchrow(
        f"{_MOVE} m WHERE m.org = $1 AND "
        "(m.state = ANY($2::text[]) OR (m.state = 'aborted' AND EXISTS ("
        "SELECT 1 FROM loom_router.move_cells c WHERE c.move_id = m.move_id))) "
        "ORDER BY m.opened_at DESC LIMIT 1",
        org,
        list(UNFINISHED),
    )
    return _move(row) if row is not None else None

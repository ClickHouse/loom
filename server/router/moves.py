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

After the flip, `backed_up` records the target's backups, `removing` records the start of
the source's removal once they are recorded, and `done` ends the move and frees its cells.
A restore of either cell of an unfinished move writes a restore's owner on its row
(`recovery`) and records what it found (`restored`); until `loom cell move recover` settles
those records (`recovered`), no owner but a recover's takes the move, and the move keeps its
cells.
"""

from __future__ import annotations

import re
import secrets
import shlex
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

from server.core import cell as cell_state
from server.core import org_names
from server.core.listed_names import quoted_name
from server.core.provider_process import PARTICIPANT_TAG
from server.router import directory, fingerprints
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
# The kinds of owner a move's row records (docs/architecture/cells.md, "Moving an org"):
# `apply` and `precopy`, `abort`, `remove`, a restore that stopped the move, and `recover`.
RUN, ABORT, REMOVE, RESTORE, RECOVER = "run", "abort", "remove", "restore", "recover"
OWNER_KINDS = (RUN, ABORT, REMOVE, RESTORE, RECOVER)
# How long after the flip a backup of the target starts, at the least, before removal may
# rest on it: a ClickHouse backup copies its tables one after another, and the hour covers
# the inserts and merges of the copy that were still landing at the flip.
BACKUP_AFTER_FLIP_S = 3600  # not a setting: the design's margin
# The most orgs one `placed` or `arrivals` call answers.
SETTLED_MAX = 1000  # not a setting: a bound on one directory call
# The longest Postgres base backup label `backed-up` records.
LABEL_MAX = 256  # not a setting: a backup tool's label is far shorter
_ID = re.compile(r"^[0-9a-f]{32}$")
# The most moves one list answers, the newest.
LIST_MAX = 1000  # not a setting: one org moves a handful of times

_COLUMNS = (
    "move_id, org, from_cell, to_cell, state, owner, owners, unwaited, opened_at, state_at, "
    "backups, removing_at, restores, restores_settled, postgres_copied_at, "
    "clickhouse_copied_at, (SELECT p.flipped_at FROM loom_router.placement_moves p "
    "WHERE p.move_id = moves.move_id) AS flipped_at"
)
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
    backups: dict[str, Any] | None = None
    removing_at: str = ""
    restores: tuple[dict[str, Any], ...] = ()
    # The leading `restores` a `recover` has settled.
    settled: int = 0
    # The end of `recover`'s last copy again of each target store, if any.
    postgres_copied_at: str = ""
    clickhouse_copied_at: str = ""
    # The flip's time, T: when the placement moved to the target.
    flipped_at: str = ""

    def kind(self, owner: str) -> str:
        return str(self.owners.get(owner, {}).get("kind", ""))

    def stopped(self) -> bool:
        """A restore's owner owns the move or is still listed, or a restore's record waits
        for a `recover` to settle it: only `recover` goes on."""
        if any(self.kind(o) == RESTORE for o in (self.owner, *self.unwaited)):
            return True
        return len(self.restores) > self.settled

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
            "backups": self.backups,
            "removing_at": self.removing_at,
            "restores": list(self.restores),
            "settled": self.settled,
            "postgres_copied_at": self.postgres_copied_at,
            "clickhouse_copied_at": self.clickhouse_copied_at,
            "flipped_at": self.flipped_at,
            "stopped": self.stopped(),
        }


def instant(value: Any) -> datetime | None:
    """An ISO 8601 time with its offset, as UTC; None for anything else."""
    try:
        parsed = datetime.fromisoformat(value) if isinstance(value, str) else None
    except ValueError:
        parsed = None
    if parsed is None or parsed.tzinfo is None:
        return None
    return parsed.astimezone(UTC)


def _iso(value: datetime | None) -> str:
    return value.isoformat() if value is not None else ""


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
        backups=dict(row["backups"]) if row["backups"] is not None else None,
        removing_at=_iso(row["removing_at"]),
        restores=tuple(row["restores"]),
        settled=int(row["restores_settled"]),
        postgres_copied_at=_iso(row["postgres_copied_at"]),
        clickhouse_copied_at=_iso(row["clickhouse_copied_at"]),
        flipped_at=_iso(row["flipped_at"]),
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


async def configured_refusal(conn: Any, cell: str, org: str, *, opening: bool = False) -> str:
    """Why `org` cannot leave `cell` while its current or next fingerprint names it: a first
    cell keeps its configured orgs; a later cell drops the org with `loom cell update`
    before the flip (a move of it opens), since its later updates refuse an org placed in
    another cell. The cell's row is read under a share lock, which `loom cell update` takes
    for update."""
    row = await conn.fetchrow(
        "SELECT is_first, current_fp, next_fp FROM loom_router.cells WHERE cell = $1 FOR SHARE",
        cell,
    )
    if row is None or org not in fingerprints.configured_orgs([row["current_fp"], row["next_fp"]]):
        return ""
    if row["is_first"]:
        return f"org {quoted_name(org)} is a configured org of the first cell, which keeps it"
    if opening:
        return ""
    return (
        f"the configuration of cell {cell!r} names org {quoted_name(org)}: run `loom cell "
        f"update --cell {cell} --config` without it, then `--finish`"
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
        if reason := await configured_refusal(conn, from_cell, org, opening=True):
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
        move = _move(row)
        if owner.owner == expected_owner:
            return move
        if owner.kind == RESTORE:
            raise MoveRefused("a restore's owner is written by `loom cell restore` alone")
        if owner.kind == RECOVER and not move.stopped():
            raise MoveRefused(f"no restore stopped move {move_id}: `recover` ends only such a move")
        if owner.kind != RECOVER and move.stopped():
            raise MoveRefused(_stopped_reason(move))
        if row["state"] == ABORTED and owner.kind not in (ABORT, RECOVER):
            raise MoveRefused(f"move {move_id} is aborted: only an abort finishes it")
        if move.kind(expected_owner) == ABORT and owner.kind not in (ABORT, RECOVER):
            raise MoveRefused(f"move {move_id} is being aborted: run `loom cell move abort`")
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


def _org_host(org: str, cell: Any) -> str:
    """The host the org is called at on a cell, given the cell's `host` and the org host
    `suffix` it serves: its org host `<org>.<suffix>` where the cell serves the router's
    org hosts, else the cell's host."""
    suffix = cell_state.normalise_host(settings.org_host_suffix)
    theirs = cell_state.normalise_host(str(cell["suffix"] or ""))
    if suffix and theirs == suffix and not org_names.label_refusal(org):
        return f"{org}.{suffix}"
    return str(cell["host"])


async def _peer_host(conn: Any, org: str, cell: str) -> str:
    """The host the org is called at once `cell` serves it."""
    row = await conn.fetchrow(
        "SELECT host, current_fp->'fields'->>'org_host_suffix' AS suffix "
        "FROM loom_router.cells WHERE cell = $1",
        cell,
    )
    return _org_host(org, row)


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
            # An update of the source that commits first is read here; one that commits
            # after it names the org again only to be refused, since the move is unfinished
            # (`directory._refuse_moving_out`).
            if reason := await configured_refusal(conn, row["from_cell"], row["org"]):
                raise MoveRefused(reason)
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
        if _move(row).kind(owner) not in (ABORT, RECOVER):
            raise MoveRefused(f"only an abort's or a recover's owner aborts move {move_id}")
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
    move. A move already freed answers its row. Refused while a restore stops the move: it
    keeps its cells, so `check` finds it, until `recover` settles it."""
    async with directory.session() as conn, conn.transaction():
        move = _move(await _for_change(conn, move_id, owner))
        if move.state != ABORTED:
            raise MoveRefused(f"move {move_id} is {move.state}: only an aborted move frees")
        if move.stopped():
            raise MoveRefused(_stopped_reason(move))
        freed = await conn.execute("DELETE FROM loom_router.move_cells WHERE move_id = $1", move_id)
        if freed != "DELETE 0":
            await _audit(conn, "move_release", {"move_id": move_id, "owner": owner})
        return move


def recover_command(org: str, to_cell: str) -> str:
    """The `loom cell move recover` line that ends a move a restore stopped. It runs with
    the target cell's configuration and the source cell's env file, which `<file>` stands
    for: the router and `loom cell restore` never hold that file's path, and `remove` does
    not hand it to the checks that print this line."""
    return (
        f"loom cell move recover --org {_shell_word(org)} --to {_shell_word(to_cell)} "
        "--source-env <file>"
    )


def _shell_word(text: str) -> str:
    """`text` quoted for a POSIX shell, each character that does not print written as its
    escape, as the CLI's `printed_command` writes a word: a stored org name may hold any
    text, and a control character must neither break the line nor drive the terminal."""
    return "".join(c if c.isprintable() else repr(c)[1:-1] for c in shlex.quote(text))


def _stopped_reason(move: Move) -> str:
    return (
        f"a restore stopped move {move.move_id}: run "
        f"`{recover_command(move.org, move.to_cell)}` first"
    )


@dataclass(frozen=True)
class Backups:
    """The target's backups removal rests on: each store's start, from the backup's own
    metadata, and the Postgres base backup's label."""

    postgres_start: datetime
    postgres_backup: str
    clickhouse_start: datetime

    def record(self) -> dict[str, str]:
        return {
            "postgres_start": self.postgres_start.isoformat(),
            "postgres_backup": self.postgres_backup,
            "clickhouse_start": self.clickhouse_start.isoformat(),
        }


def watermark(flipped_at: datetime, copied_at: datetime | None) -> datetime:
    """A target store's W: the flip, or the end of `recover`'s last copy again of the store
    when that is later. A backup holds the copy once it started an hour past W."""
    return max(flipped_at, copied_at or flipped_at)


def backups_refusal(backups: Backups, watermarks: dict[str, datetime], now: datetime) -> str:
    """Why removal cannot rest on `backups`: a start after `now`, or one less than
    `BACKUP_AFTER_FLIP_S` after its store's W (`watermarks`, by store)."""
    for store, start in (
        ("Postgres", backups.postgres_start),
        ("ClickHouse", backups.clickhouse_start),
    ):
        earliest = watermarks[store] + timedelta(seconds=BACKUP_AFTER_FLIP_S)
        if start > now:
            return f"the {store} backup's start {start.isoformat()} is after now"
        if start < earliest:
            return (
                f"the {store} backup started at {start.isoformat()}, before "
                f"{earliest.isoformat()}: removal rests only on a backup that started an hour "
                "or more after the flip and after the store's last copy again"
            )
    return ""


async def backed_up(move_id: str, backups: Backups) -> Move:
    """Record the target's backups on a flipped move whose removal has not started,
    audited; refused while a restore stopped the move."""
    async with directory.session() as conn, conn.transaction():
        row = await conn.fetchrow(f"{_MOVE} WHERE move_id = $1 FOR UPDATE", move_id)
        if row is None:
            raise NoSuchMove(f"the directory holds no move {move_id!r}")
        move = _move(row)
        if move.state != FLIPPED:
            raise MoveRefused(
                f"move {move_id} is {move.state}: backups are recorded once it flipped"
            )
        if move.removing_at:
            raise MoveRefused(f"move {move_id}'s removal has started on the backups it recorded")
        if move.stopped():
            raise MoveRefused(_stopped_reason(move))
        now = await conn.fetchval("SELECT now()")
        watermarks = {
            "Postgres": watermark(row["flipped_at"], row["postgres_copied_at"]),
            "ClickHouse": watermark(row["flipped_at"], row["clickhouse_copied_at"]),
        }
        if reason := backups_refusal(backups, watermarks, now):
            raise MoveRefused(reason)
        changed = await conn.fetchrow(
            f"UPDATE loom_router.moves SET backups = $2::jsonb WHERE move_id = $1 "
            f"RETURNING {_COLUMNS}",
            move_id,
            backups.record(),
        )
        await _audit(conn, "move_backed_up", {"move_id": move_id, **backups.record()})
        return _move(changed)


async def removing(move_id: str, owner: str) -> Move:
    """Record the start of the source's removal under its `remove` owner, once the
    target's backups are recorded; a start already recorded answers the row. From here no
    reverse move or copy from the source is possible: the source's copy is no longer
    whole."""
    async with directory.session() as conn, conn.transaction():
        row = await _for_change(conn, move_id, owner)
        move = _move(row)
        if move.kind(owner) != REMOVE:
            raise MoveRefused(f"move {move_id}'s removal is recorded by a removal's owner alone")
        if move.state != FLIPPED:
            raise MoveRefused(f"move {move_id} is {move.state}: only a flipped move is removed")
        if move.backups is None:
            raise MoveRefused(
                f"move {move_id} records no backup of the target: run `loom cell move "
                "backed-up` once a backup that started an hour after the flip has finished"
            )
        if move.removing_at:
            return move
        changed = await conn.fetchrow(
            "UPDATE loom_router.moves SET removing_at = now() WHERE move_id = $1 "
            f"RETURNING {_COLUMNS}",
            move_id,
        )
        await _audit(conn, "move_removing", {"move_id": move_id, "org": move.org})
        return _move(changed)


async def done(move_id: str, owner: str) -> Move:
    """End a flipped move whose removal has started and finished under `owner`: the move
    becomes `done` and frees its cells. A move already done answers its row."""
    async with directory.session() as conn, conn.transaction():
        row = await _for_change(conn, move_id, owner)
        move = _move(row)
        if move.state == DONE:
            return move
        if move.kind(owner) != REMOVE:
            raise MoveRefused(f"move {move_id} is ended by a removal's owner alone")
        if move.state != FLIPPED or not move.removing_at:
            raise MoveRefused(f"move {move_id} is {move.state}: it ends once removal has run")
        changed = await conn.fetchrow(
            "UPDATE loom_router.moves SET state = 'done', state_at = now() WHERE move_id = $1 "
            f"RETURNING {_COLUMNS}",
            move_id,
        )
        await conn.execute("DELETE FROM loom_router.move_cells WHERE move_id = $1", move_id)
        await _audit(conn, "move_done", {"move_id": move_id, "org": move.org})
        return _move(changed)


async def recovery(cell: str, owner: Owner) -> Move | None:
    """A restore of `cell` stops the move that names it, if one does: `owner`, a
    restore's, becomes the move's owner and lists the owner it replaces, so no command of
    the move but `recover` goes on. None when no move names the cell: every move it took
    part in has ended. `done` and `release` free a cell under the move's row lock, so the
    cell's row is read again under that lock."""
    if owner.kind != RESTORE:
        raise MoveRefused("a move is stopped by a restore's owner alone")
    async with directory.session() as conn, conn.transaction():
        move_id = await conn.fetchval(
            "SELECT move_id FROM loom_router.move_cells WHERE cell = $1", cell
        )
        if move_id is None:
            return None
        row = await conn.fetchrow(f"{_MOVE} WHERE move_id = $1 FOR UPDATE", move_id)
        still = await conn.fetchval(
            "SELECT count(*) FROM loom_router.move_cells WHERE cell = $1 AND move_id = $2",
            cell,
            move_id,
        )
        if not still:
            return None
        unwaited = [o for o in row["unwaited"] if o != row["owner"]] + [row["owner"]]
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
            "move_restore",
            {"move_id": move_id, "cell": cell, "from": row["owner"], "to": owner.owner},
        )
        return _move(changed)


async def restored(move_id: str, owner: str, found: dict[str, Any]) -> Move:
    """Append what a restore found at a cell of the move to the move's `restores`, under
    the restore's own owner: the cell, the org's row as the store came back and the
    restored stores' points, which `recover` judges the target's stores by. A rerun of the
    restore appends again; `recover` reads a row sealed by an earlier restore through to
    the row that restore found."""
    async with directory.session() as conn, conn.transaction():
        row = await _for_change(conn, move_id, owner)
        if _move(row).kind(owner) != RESTORE:
            raise MoveRefused(f"move {move_id} records a restore under a restore's owner alone")
        changed = await conn.fetchrow(
            "UPDATE loom_router.moves SET restores = restores || jsonb_build_array($2::jsonb) "
            f"WHERE move_id = $1 RETURNING {_COLUMNS}",
            move_id,
            {**found, "owner": owner},
        )
        await _audit(conn, "move_restored", {"move_id": move_id, **found})
        return _move(changed)


async def recovered(move_id: str, owner: str, copied: list[str]) -> Move:
    """`recover` ended under `owner`, the move `flipped` or `aborted`: every restore record
    so far is settled, and each target store of `copied` records the end of its copy again,
    its W, which clears the recorded backups, since each started before it."""
    async with directory.session() as conn, conn.transaction():
        row = await _for_change(conn, move_id, owner)
        move = _move(row)
        if move.kind(owner) != RECOVER:
            raise MoveRefused(f"move {move_id} is settled by a `recover`'s owner alone")
        if move.state not in ((FLIPPED,) if copied else (FLIPPED, ABORTED)):
            raise MoveRefused(
                f"move {move_id} is {move.state}: `recover` ends it flipped, or aborted with "
                "nothing copied again"
            )
        changed = await conn.fetchrow(
            "UPDATE loom_router.moves SET restores_settled = jsonb_array_length(restores), "
            "postgres_copied_at = CASE WHEN $2::boolean THEN now() ELSE postgres_copied_at END, "
            "clickhouse_copied_at = CASE WHEN $3::boolean THEN now() "
            "ELSE clickhouse_copied_at END, "
            "backups = CASE WHEN $2::boolean OR $3::boolean THEN NULL ELSE backups END "
            f"WHERE move_id = $1 RETURNING {_COLUMNS}",
            move_id,
            "postgres" in copied,
            "clickhouse" in copied,
        )
        await _audit(conn, "move_recovered", {"move_id": move_id, "copied": sorted(copied)})
        return _move(changed)


async def placed(cell: str, orgs: list[str]) -> dict[str, dict[str, Any]]:
    """For each of `orgs`, the cell it is placed on (None for an org placed nowhere), the
    host it is called at there, whether the last ended move of it that named `cell` left
    it elsewhere (`left`): a move from `cell` that ended `done`, or one into `cell` that
    was aborted, and when that move opened (`last_opened`, None where no ended move named
    `cell`). What a restore no move names settles a tenancy row by: a row of an org placed
    elsewhere is emptied only where such a move took the org away and names the org's host
    there, and it is that move's end only where it changed an hour or more after the move
    opened."""
    async with directory.session() as conn:
        rows = await conn.fetch(
            "SELECT o.org, p.cell, c.host, c.current_fp->'fields'->>'org_host_suffix' AS "
            "suffix, coalesce((m.state = 'done' AND m.from_cell = $2) "
            "OR (m.state = 'aborted' AND m.to_cell = $2), false) AS left_cell, "
            "m.opened_at AS last_opened FROM unnest($1::text[]) AS o(org) "
            "LEFT JOIN loom_router.placements p ON p.org = o.org "
            "LEFT JOIN loom_router.cells c ON c.cell = p.cell "
            "LEFT JOIN LATERAL (SELECT e.state, e.from_cell, e.to_cell, e.opened_at "
            "FROM loom_router.moves e WHERE e.org = o.org AND e.state IN ('done', 'aborted') "
            "AND $2 IN (e.from_cell, e.to_cell) ORDER BY e.opened_at DESC LIMIT 1) m ON true",
            orgs,
            cell,
        )
    return {
        str(r["org"]): {
            "cell": r["cell"],
            "host": _org_host(str(r["org"]), r) if r["cell"] is not None else None,
            "left": bool(r["left_cell"]),
            "last_opened": _iso(r["last_opened"]) or None,
        }
        for r in rows
    }


async def arrivals(cell: str, before: datetime | None) -> list[dict[str, Any]]:
    """The orgs placed on `cell` whose last finished move targeted it and whose last W (the
    flip, or the end of a later copy again) lies less than `BACKUP_AFTER_FLIP_S` before
    `before` (every such org when `before` is None): a restore of `cell` to a point before
    then may lack the copy the move left there, oldest first. Refused past `SETTLED_MAX`,
    which no restore can check, rather than leaving the newest out."""
    async with directory.session() as conn:
        rows = await conn.fetch(
            "SELECT DISTINCT ON (m.org) m.org, m.move_id, m.to_cell, pm.flipped_at, "
            "greatest(pm.flipped_at, m.postgres_copied_at, m.clickhouse_copied_at) AS w "
            "FROM loom_router.moves m "
            "JOIN loom_router.placement_moves pm ON pm.move_id = m.move_id "
            "WHERE m.state = 'done' AND m.org IN "
            "(SELECT p.org FROM loom_router.placements p WHERE p.cell = $1) "
            "ORDER BY m.org, pm.flipped_at DESC",
            cell,
        )
    out = []
    for r in sorted(rows, key=lambda r: r["flipped_at"]):
        safe_from = r["w"] + timedelta(seconds=BACKUP_AFTER_FLIP_S)
        if r["to_cell"] == cell and (before is None or before < safe_from):
            out.append(
                {
                    "org": str(r["org"]),
                    "move_id": str(r["move_id"]),
                    "flipped_at": r["flipped_at"].isoformat(),
                    "safe_from": safe_from.isoformat(),
                }
            )
    if len(out) > SETTLED_MAX:
        raise MoveRefused(
            f"{len(out)} orgs moved to cell {cell} may lack their move's copy at the "
            f"restored points, more than the {SETTLED_MAX} one restore checks: restore "
            "from later backups and give the stores' points"
        )
    return out


async def unfinished(conn: Any, org: str) -> Move | None:
    """`org`'s unfinished move, or an aborted one that still holds its cells, read in the
    caller's transaction; None when there is none."""
    row = await conn.fetchrow(
        # No alias: `_COLUMNS` reads the flip's time by the table's own name.
        f"{_MOVE} WHERE org = $1 AND "
        "(state = ANY($2::text[]) OR (state = 'aborted' AND EXISTS ("
        "SELECT 1 FROM loom_router.move_cells c WHERE c.move_id = moves.move_id))) "
        "ORDER BY opened_at DESC LIMIT 1",
        org,
        list(UNFINISHED),
    )
    return _move(row) if row is not None else None

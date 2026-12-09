"""The org directory (docs/architecture/cells.md, "The org directory"): the platform's one
registry of orgs, a row per org beside its placement, written only by the router. The first
cell creates, reads, lists and updates rows for a platform admin; each cell reads the feed
of its own orgs, registers the orgs placed on it that have no row (backfill), posts back a
row a directory restore rewound (the carry) and posts `reconciled` once it has read its
feed to the end. The database writes the feed itself (router migration 006).

Every write that names an org takes its name lock first (`directory.lock_names`). A row of
an org placed on a cell that has not posted `reconciled` for its current mutation
generation is not written (409 `DIRECTORY_RECONCILING`): the cell may be reloading after a
restore or a claim, and the reload compares versions.
"""

from __future__ import annotations

import hashlib
from collections.abc import Callable
from typing import Any

from server.core import org_names
from server.router import directory
from server.router.directory import ACTIVE

FEED_PAGE = 1000  # not a setting: entries per changes answer
BACKFILL_BATCH = 500  # not a setting: orgs registered per backfill call
LIST_MAX = 500  # not a setting: rows per org.list page
RECONCILE_RETRY_S = 5  # not a setting: a cell's sync worker reads every 2 s

_FIELDS = (
    "d.org, d.state, d.display_name, d.legacy_name, d.origin, d.version, d.created_at, "
    "d.updated_at, p.cell"
)
_ROWS = (
    f"SELECT {_FIELDS} FROM loom_router.org_directory d JOIN loom_router.placements p USING (org)"
)
_CREATED = (
    f"SELECT d.request_hash, {_FIELDS} FROM loom_router.org_directory d "
    "JOIN loom_router.placements p USING (org) WHERE d.org = $1"
)
_CALLER = (
    f"SELECT {directory.CELL_COLUMNS}, reconciled_generation FROM loom_router.cells WHERE cell = $1"
)
# The fields a carry posts back beside its version. Not the state: this build writes
# `active` alone (`directory.OrgState`).
CARRIED = ("display_name", "legacy_name", "origin")


class OrgRefused(directory.Refusal):
    """A refusal the route answers with `status` and `code`."""

    def __init__(self, reason: str, *, status: int, code: str = "", retry_after_s: int = 0) -> None:
        super().__init__(reason)
        self.status, self.code, self.retry_after_s = status, code, retry_after_s


def _unauthorized() -> OrgRefused:
    return OrgRefused("the credential names no cell of this directory", status=401)


def _exists(name: str, why: str) -> OrgRefused:
    return OrgRefused(f"org {name!r} exists: {why}", status=409, code="ORG_EXISTS")


def _not_found(name: str) -> OrgRefused:
    return OrgRefused(f"the org directory has no org {name!r}", status=404, code="ORG_NOT_FOUND")


def request_hash(name: str, display_name: str, origin: str) -> bytes:
    """A create request's SHA-256 over its length-prefixed fields, so the same request,
    however its fields were ordered on the wire, hashes the same."""
    digest = hashlib.sha256()
    for field in (name, display_name, origin):
        raw = field.encode()
        digest.update(len(raw).to_bytes(4, "big") + raw)
    return digest.digest()


def answer(row: Any) -> dict[str, Any]:
    """A directory row as the routes answer it, times in ISO 8601."""
    out = {
        k: row[k]
        for k in ("org", "state", "display_name", "legacy_name", "origin", "version", "cell")
    }
    out["created_at"] = row["created_at"].isoformat()
    out["updated_at"] = row["updated_at"].isoformat()
    return out


async def _caller(
    conn: Any, cell_name: str, presented: str, *, first: bool = False, lock: bool = False
) -> Any:
    """The calling cell's row, locked FOR UPDATE when `lock`, refused (401) unless
    `presented` is its credential, and (403) unless it is the first cell when `first`."""
    row = await conn.fetchrow(f"{_CALLER} FOR UPDATE" if lock else _CALLER, cell_name)
    if row is None or not directory.holds(
        presented, (row["credential_sha256"], row["credential_next_sha256"])
    ):
        raise _unauthorized()
    if first and not row["is_first"]:
        raise OrgRefused("only the first cell administers orgs", status=403)
    return row


def _reconciling(row: Any) -> OrgRefused | None:
    """The refusal of a write for an org on cell `row` until it posted `reconciled`."""
    if row["reconciled_generation"] == row["mutation_generation"]:
        return None
    return OrgRefused(
        f"cell {row['cell']!r} has not read the org directory to its end since its last "
        "control claim or directory restore",
        status=409,
        code="DIRECTORY_RECONCILING",
        retry_after_s=RECONCILE_RETRY_S,
    )


async def _audit(conn: Any, actor: str, action: str, detail: dict[str, Any]) -> None:
    await conn.execute(
        "INSERT INTO loom_router.audit (actor, action, detail) VALUES ($1, $2, $3)",
        actor,
        action,
        detail,
    )


async def create(
    cell_name: str,
    presented: str,
    *,
    name: str,
    display_name: str,
    origin: org_names.OrgOrigin,
    actor: str,
    refusal: Callable[[directory.Cell], str],
) -> dict[str, Any]:
    """Create org `name` on the first cell: its placement and its row, active, in one
    transaction under the name lock, the placement lock and the cell row's lock, the order
    `directory.place` keeps. The same request answers the row it made, at any age; any other
    holder of the name answers 409 `ORG_EXISTS`. `refusal` judges the locked cell row as a
    placement does; a refused or full cell answers 409 `CELL_FULL` and writes nothing."""
    digest = request_hash(name, display_name, origin)
    async with directory.session() as conn, conn.transaction():
        await directory.lock_names(conn, [name])
        await directory.lock_placement(conn, name)
        caller = await _caller(conn, cell_name, presented, first=True, lock=True)
        existing = await conn.fetchrow(_CREATED, name)
        if existing is not None:
            if existing["request_hash"] is not None and bytes(existing["request_hash"]) == digest:
                return answer(existing)
            raise _exists(name, "another request created it, or it was registered")
        if await conn.fetchval("SELECT 1 FROM loom_router.placements WHERE org = $1", name):
            raise _exists(name, "it is placed, and backfill registers it")
        if variant := await directory.case_variant(conn, name):
            raise _exists(name, f"another spelling of org {variant!r}")
        if reason := org_names.refusal(
            name, await directory.reserved_names(conn), reserved_ok=origin == "admin"
        ):
            raise OrgRefused(reason, status=400, code="VALIDATION_FAILED")
        if refused := _reconciling(caller):
            raise refused
        try:
            await directory.place_one(conn, name, cell_name, directory.cell_of(caller), refusal)
        except directory.PlacementRefused as e:
            raise OrgRefused(e.reason, status=409, code="CELL_FULL") from None
        await conn.execute(
            "INSERT INTO loom_router.org_directory (org, state, display_name, origin, "
            "request_hash, version) VALUES ($1, $2, $3, $4, $5, 1)",
            name,
            ACTIVE,
            display_name,
            origin,
            digest,
        )
        await _audit(conn, actor, "org_create", {"org": name, "cell": cell_name, "origin": origin})
        return answer(await conn.fetchrow(f"{_ROWS} WHERE d.org = $1", name))


async def get(cell_name: str, presented: str, name: str) -> dict[str, Any]:
    async with directory.session() as conn:
        await _caller(conn, cell_name, presented, first=True)
        row = await conn.fetchrow(f"{_ROWS} WHERE d.org = $1", name)
    if row is None:
        raise _not_found(name)
    return answer(row)


async def list_orgs(
    cell_name: str,
    presented: str,
    *,
    after: str,
    limit: int,
    state: str | None,
    cell: str | None,
    origin: str | None,
) -> list[dict[str, Any]]:
    """Rows after org `after`, in name order, matching every filter given."""
    async with directory.session() as conn:
        await _caller(conn, cell_name, presented, first=True)
        rows = await conn.fetch(
            f"{_ROWS} WHERE d.org > $1 AND ($2::text IS NULL OR d.state = $2) "
            "AND ($3::text IS NULL OR p.cell = $3) AND ($4::text IS NULL OR d.origin = $4) "
            "ORDER BY d.org LIMIT $5",
            after,
            state,
            cell,
            origin,
            min(limit, LIST_MAX),
        )
    return [answer(r) for r in rows]


async def update(
    cell_name: str, presented: str, *, name: str, version: int, display_name: str, actor: str
) -> dict[str, Any]:
    """Rename org `name`'s display name if its row is at `version` (else 409
    `PRECONDITION_FAILED`); the row at the next version. No state: see `OrgState`."""
    async with directory.session() as conn, conn.transaction():
        await directory.lock_names(conn, [name])
        await _caller(conn, cell_name, presented, first=True)
        row = await conn.fetchrow(f"{_ROWS} WHERE d.org = $1 FOR UPDATE OF d", name)
        if row is None:
            raise _not_found(name)
        if row["version"] != version:
            raise OrgRefused(
                f"org {name!r} is at version {row['version']}, not {version}: read it again",
                status=409,
                code="PRECONDITION_FAILED",
            )
        if refused := _reconciling(await conn.fetchrow(_CALLER, row["cell"])):
            raise refused
        await conn.execute(
            "UPDATE loom_router.org_directory SET display_name = $2, version = version + 1, "
            "updated_at = now() WHERE org = $1",
            name,
            display_name,
        )
        await _audit(conn, actor, "org_update", {"org": name, "version": version + 1})
        return answer(await conn.fetchrow(f"{_ROWS} WHERE d.org = $1", name))


async def changes(cell_name: str, presented: str, after: int) -> dict[str, Any]:
    """The feed of the calling cell's orgs past seq `after`, in seq order, each with its
    directory row (None for a placement with none); the cell's mutation generation, read
    first: a cell whose stored generation differs reads again from seq 0; and `cursor`,
    the seq to ask after next."""
    async with directory.session() as conn:
        caller = await _caller(conn, cell_name, presented)
        # The feed is in commit order, so every entry at or below the highest seq read now
        # has committed, and a short page holds every entry of the cell's orgs up to it.
        top = await conn.fetchval("SELECT coalesce(max(seq), 0) FROM loom_router.org_feed")
        rows = await conn.fetch(
            f"SELECT f.org AS fed, f.seq, {_FIELDS} FROM loom_router.org_feed f "
            "JOIN loom_router.placements p ON p.org = f.org AND p.cell = $1 "
            "LEFT JOIN loom_router.org_directory d ON d.org = f.org "
            "WHERE f.seq > $2 AND f.seq <= $4 ORDER BY f.seq LIMIT $3",
            cell_name,
            after,
            FEED_PAGE,
            top,
        )
    more = len(rows) == FEED_PAGE
    return {
        "generation": str(caller["mutation_generation"]),
        "reconciled": caller["reconciled_generation"] == caller["mutation_generation"],
        "changes": [
            {"org": r["fed"], "seq": r["seq"], "row": answer(r) if r["org"] else None} for r in rows
        ],
        "more": more,
        "cursor": rows[-1]["seq"] if more else max(top, after),
    }


async def backfill(cell_name: str, presented: str) -> dict[str, Any]:
    """Register up to BACKFILL_BATCH orgs placed on the calling cell with no row (origin
    `backfill`); `more` says whether to call again, and `seq` is the feed's last seq of
    the cell's orgs once the batch committed, which the cell's sync worker must reach
    before every registered org has its loom.orgs row."""
    async with directory.session() as conn:
        async with conn.transaction():
            found = await conn.fetch(
                "SELECT p.org FROM loom_router.placements p WHERE p.cell = $1 AND NOT EXISTS "
                "(SELECT 1 FROM loom_router.org_directory d WHERE d.org = p.org) "
                "ORDER BY p.org LIMIT $2",
                cell_name,
                BACKFILL_BATCH,
            )
            orgs = [str(r["org"]) for r in found]
            # Name locks before the cell row's, the order every other writer takes.
            await directory.lock_names(conn, orgs)
            caller = await _caller(conn, cell_name, presented)
            if refused := _reconciling(caller):
                raise refused
            taken = await directory.reserved_names(conn)
            written = await directory.register_orgs(conn, cell_name, orgs, "backfill", taken)
            # A call that registers nothing writes no audit row: the org_backfill worker
            # calls every minute until the cell is backfilled, with the registry off forever.
            if written:
                await _audit(
                    conn,
                    f"cell:{cell_name}",
                    "org_backfill",
                    {"cell": cell_name, "registered": len(written)},
                )
        # After the commit, which wrote the feed entries.
        seq = await conn.fetchval(
            "SELECT coalesce(max(f.seq), 0) FROM loom_router.org_feed f "
            "JOIN loom_router.placements p ON p.org = f.org WHERE p.cell = $1",
            cell_name,
        )
    return {"registered": len(written), "more": len(orgs) == BACKFILL_BATCH, "seq": int(seq)}


async def reconciled(cell_name: str, presented: str, generation: str) -> bool:
    """Record that the calling cell read its feed to the end under `generation`; False
    when that is no longer its mutation generation (a claim since: read again)."""
    async with directory.session() as conn, conn.transaction():
        caller = await _caller(conn, cell_name, presented)
        if str(caller["mutation_generation"]) != generation:
            return False
        if caller["reconciled_generation"] == caller["mutation_generation"]:
            return True
        # The generation the cell read under, and only while it is still the cell's: a
        # claim committed since the read above is never recorded as read.
        written = await conn.fetchval(
            "UPDATE loom_router.cells SET reconciled_generation = mutation_generation "
            "WHERE cell = $1 AND mutation_generation = $2::uuid RETURNING cell",
            cell_name,
            generation,
        )
        if written is None:
            return False
        await _audit(conn, f"cell:{cell_name}", "org_reconciled", {"cell": cell_name})
    return True


async def carry(cell_name: str, presented: str, org: str, row: dict[str, Any]) -> dict[str, Any]:
    """Write back the calling cell's copy of `org`'s row, which a directory restore rewound:
    only for an org placed on the cell, and only when the copy's version is above the
    directory's; it lands one version above the copy's."""
    async with directory.session() as conn, conn.transaction():
        await directory.lock_names(conn, [org])
        await _caller(conn, cell_name, presented)
        placed = await conn.fetchval("SELECT cell FROM loom_router.placements WHERE org = $1", org)
        if placed != cell_name:
            raise OrgRefused(
                f"org {org!r} is not placed on cell {cell_name!r} in this directory",
                status=409,
                code="ORG_NOT_PLACED",
            )
        held = await conn.fetchval(
            "SELECT version FROM loom_router.org_directory WHERE org = $1 FOR UPDATE", org
        )
        if held is not None and held >= row["version"]:
            raise OrgRefused(
                f"org {org!r} is at version {held} in the directory: nothing to carry",
                status=409,
                code="PRECONDITION_FAILED",
            )
        await conn.execute(
            "INSERT INTO loom_router.org_directory (org, state, display_name, legacy_name, "
            "origin, version) VALUES ($1, $2, $3, $4, $5, $6) "
            "ON CONFLICT (org) DO UPDATE SET display_name = excluded.display_name, "
            "legacy_name = excluded.legacy_name, origin = excluded.origin, "
            "version = excluded.version, updated_at = now()",
            org,
            ACTIVE,
            *(row[k] for k in CARRIED),
            row["version"] + 1,
        )
        await _audit(conn, f"cell:{cell_name}", "org_carry", {"org": org, "cell": cell_name})
        return answer(await conn.fetchrow(f"{_ROWS} WHERE d.org = $1", org))

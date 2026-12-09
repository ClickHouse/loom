"""The org registry as a cell's processes see it (docs/architecture/cells.md, "The org
registry").

On a cell (LOOM_CELL set), every server process and the workers child hold the live rows
of `loom.orgs` in memory. Before its first cell-state read a process writes its
`loom.cell_readers` row (`enroll`), so a writer's fence can see it. `cell.refresh` reads
the registry in its cell-state transaction (`read`), which writes nothing: the first read
loads the map, and each read returns the rows whose `change_seq` passed the cursor.
`apply` installs what the read found once its transaction commits, and `acknowledge` then
records when this process read and which `change_seq` it has applied (the
acknowledgement a writer's fence waits on). A CLI holds no map and reads the one row it
needs, a deleted row reading as none, as in the map.

`lookup` answers what the registry says about one org, and `server.auth.tenancy` turns
the answer into a refusal: a row that is not `active` (a state this build does not know
included) everywhere, no row only where this cell would serve, record or place the org.
Required (`loom.org_registry_state.required_at`) is a Postgres fact, never cleared. With
LOOM_CELL unset nothing here runs: an org is a token claim.
"""

from __future__ import annotations

import dataclasses
import logging
import math
import time
from typing import Any

from server.core import pg
from server.core.errors import BackendUnavailableError, caller_text
from server.core.provider_process import process_identity

log = logging.getLogger(__name__)

# The ClickHouse migration whose build runs this gate: a writer of `loom.orgs` and the
# switch that sets `required_at` wait for every live replica at it or later
# (`instances.every_live_replica_at`). Tied to the file by tests/unit/test_org_registry.py.
GATE_MIGRATION = 162

PAGE = 5_000  # not a setting: rows per load page and per delta page
READER_ROW_DAYS = 1  # not a setting: far past a fence's window (the stale bound plus one refresh)
SWEEP_EVERY_S = 600.0  # not a setting: the rows it deletes are a day old

_MAX_SEQ = "SELECT coalesce(max(change_seq), 0) FROM loom.orgs"
_REQUIRED = "SELECT EXISTS (SELECT 1 FROM loom.org_registry_state)"
_LOAD = (
    "SELECT org, state FROM loom.orgs WHERE state <> 'deleted' AND org > $1 ORDER BY org LIMIT $2"
)
_DELTA = (
    "SELECT org, state, change_seq FROM loom.orgs "
    "WHERE change_seq > $1 ORDER BY change_seq LIMIT $2"
)
_ACK = (
    "INSERT INTO loom.cell_readers (participant, read_at, orgs_seq) VALUES ($1, now(), $2) "
    "ON CONFLICT (participant) DO UPDATE SET read_at = excluded.read_at, "
    "orgs_seq = excluded.orgs_seq"
)
_ENROLL = (
    "INSERT INTO loom.cell_readers (participant, read_at, orgs_seq) VALUES ($1, now(), 0) "
    "ON CONFLICT (participant) DO UPDATE SET read_at = excluded.read_at, orgs_seq = 0"
)
_ROW = (
    "SELECT EXISTS (SELECT 1 FROM loom.org_registry_state) AS required, "
    "(SELECT state FROM loom.orgs WHERE org = $1 AND state <> 'deleted') AS state"
)
_SWEEP_READERS = (
    f"DELETE FROM loom.cell_readers WHERE read_at < now() - interval '{READER_ROW_DAYS} day'"
)
# The acknowledgement and the sweep commit after the local flush only, so a stalled
# synchronous standby holds neither. An acknowledgement a failover loses leaves the
# process's older row, which only makes a fence wait longer. The row `enroll` writes
# commits as every write does: a fence that lost it would not wait for the process.
LOCAL_COMMIT = "SET LOCAL synchronous_commit = local"


@dataclasses.dataclass(frozen=True)
class RegistryRead:
    """What one cell-state read found in the registry."""

    loaded: dict[str, str] | None  # the first read's map of live orgs; None after it
    cursor: int  # the `change_seq` that `rows` start after
    rows: list[Any]  # the rows changed past the cursor, in seq order
    required: bool  # whether the registry is required


@dataclasses.dataclass(frozen=True)
class RegistryAnswer:
    """What the registry says about one org as this process sees it."""

    state: str | None  # its row's state; None for no live row
    required: bool  # whether the registry is required

    @property
    def missing(self) -> bool:
        """No row where the registry requires one."""
        return self.state is None and self.required

    @property
    def suspended(self) -> bool:
        """A row in any state but `active`: suspended, or a state this build does not know."""
        return self.state is not None and self.state != "active"

    @property
    def admits(self) -> bool:
        return not (self.missing or self.suspended)


_holds = False  # set by boot in a server process and the workers child on a cell
_loaded = False
_orgs: dict[str, str] = {}  # each live org's state
_cursor = 0
_required = False
_swept_at = -math.inf


def _reset_for_tests() -> None:
    global _holds, _loaded, _orgs, _cursor, _required, _swept_at
    _holds = _loaded = _required = False
    _orgs, _cursor, _swept_at = {}, 0, -math.inf


def hold() -> None:
    """This process serves on a cell: its cell-state reads load the map and acknowledge."""
    global _holds
    _holds = True


def holds() -> bool:
    return _holds


async def _load(conn: Any) -> tuple[dict[str, str], int]:
    """Every live row, and the cursor: the largest `change_seq` read before the pages. A
    write that lands between two pages has a larger seq, so the next delta delivers it,
    while a cursor taken from the pages could pass a write to a row already read."""
    cursor = int(await conn.fetchval(_MAX_SEQ))
    orgs: dict[str, str] = {}
    after = ""
    while True:
        rows = await conn.fetch(_LOAD, after, PAGE)
        for r in rows:
            orgs[r["org"]] = r["state"]
        if len(rows) < PAGE:
            break
        after = rows[-1]["org"]
    return orgs, cursor


async def read(conn: Any) -> RegistryRead:
    """The registry's part of a cell-state read, on its transaction: the load on the
    first read, then the rows past the cursor."""
    loaded, cursor = (None, _cursor) if _loaded else await _load(conn)
    rows: list[Any] = []
    after = cursor
    while True:
        page = await conn.fetch(_DELTA, after, PAGE)
        rows.extend(page)
        if len(page) < PAGE:
            break
        after = page[-1]["change_seq"]
    return RegistryRead(loaded, cursor, rows, bool(await conn.fetchval(_REQUIRED)))


def apply(found: RegistryRead) -> None:
    """Install what a read found once its transaction committed; `cell.refresh` runs one
    read at a time. A deleted row leaves the map."""
    global _orgs, _cursor, _required, _loaded
    if found.loaded is not None:
        _orgs, _cursor, _loaded = found.loaded, found.cursor, True
        log.info("org registry: %d live orgs loaded at change_seq %d", len(_orgs), _cursor)
    for r in found.rows:
        if r["state"] == "deleted":
            _orgs.pop(r["org"], None)
        else:
            _orgs[r["org"]] = r["state"]
        _cursor = int(r["change_seq"])
    _required = found.required


async def enroll() -> None:
    """Before the first cell-state read, write this process's `loom.cell_readers` row at
    seq 0 and commit it. A fence that reads the table after its write committed then
    either finds this process and waits for its acknowledgement, or missed the row because
    it committed later, and the read then starts after the write. Raises when the row is
    not written, failing the read: the process stays gated."""
    if _loaded:
        return
    async with pg.transaction() as conn:
        await conn.execute(_ENROLL, str(process_identity()))


async def acknowledge() -> bool:
    """Record that this process read the cell state just now and has applied the registry
    up to its cursor, in a transaction of its own after `apply`, and return whether it was
    written. On a failure the process keeps the fresh map, but `cell.refresh` keeps the
    last view, so the gate closes at the stale bound before a fence's window passes this
    process's last acknowledgement."""
    try:
        async with pg.transaction() as conn:
            await conn.execute(LOCAL_COMMIT)
            await conn.execute(_ACK, str(process_identity()), _cursor)
    except Exception as e:  # noqa: BLE001 — a failed acknowledgement fails the read, not the loop
        log.warning("org registry: acknowledgement not written: %s", e)
        return False
    return True


async def lookup(org: str) -> RegistryAnswer:
    """`org`'s row: from the map in a process that holds one, else one point read, refused
    (503) when Postgres cannot answer it."""
    if _loaded:
        return RegistryAnswer(_orgs.get(org), _required)
    return await _read_row(org)


async def _read_row(org: str) -> RegistryAnswer:
    try:
        row = await pg.fetchrow(_ROW, org)
    except Exception as e:  # re-raised as 503: an unread registry refuses, never serves
        raise BackendUnavailableError(
            f"this cell cannot read its org registry for org {org!r}: {caller_text(e)}",
            operation="org_registry",
        ) from e
    return RegistryAnswer(row["state"], bool(row["required"]))


async def required(conn: Any) -> bool:
    """Whether the registry is required, on `conn` (a CLI's own session)."""
    return bool(await conn.fetchval(_REQUIRED))


def sweep_readers() -> None:
    """Start deleting the acknowledgement rows of processes that have not read the cell
    state for a day, at most once per `SWEEP_EVERY_S`. The heartbeat leader calls it on
    each beat; the delete runs apart from the beat, so a slow Postgres never holds it, and
    a failure waits for the next sweep."""
    global _swept_at
    if not _holds or time.monotonic() - _swept_at < SWEEP_EVERY_S:
        return
    _swept_at = time.monotonic()
    from server.core.background import create_deferred_task

    create_deferred_task(_sweep(), name="cell-reader-sweep")


async def _sweep() -> None:
    try:
        async with pg.transaction() as conn:
            await conn.execute(LOCAL_COMMIT)
            await conn.execute(_SWEEP_READERS)
    except Exception as e:  # noqa: BLE001 — a later sweep retries
        log.warning("cell reader sweep failed: %s", e)

"""The org registry as a cell's processes see it: each holds the live rows of `loom.orgs`
in memory, reads the changes in its cell-state read and acknowledges them in
`loom.cell_readers`; a CLI reads the one row it needs. The fence argument is in
docs/architecture/cells.md, "The org registry".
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
from server.settings import settings

log = logging.getLogger(__name__)

# The ClickHouse migration whose build runs this gate: the switch that sets `required_at`,
# and any writer of a state other than `active`, wait for every live replica at it or later
# (`instances.every_live_replica_at`). Tied to the file by tests/unit/test_org_registry.py.
GATE_MIGRATION = 166

PAGE = 5_000  # not a setting: rows per load page and per delta page
# The lock every writer of loom.orgs takes before it takes a change_seq from
# loom.orgs_change_seq and holds to its commit, so seqs commit in order and the delta skips
# none (`pg_advisory_xact_lock(bigint)`).
ORGS_SEQ_LOCK = 0x6C6F6F6D_6F726773  # "loomorgs"
READER_ROW_DAYS = 1  # not a setting: far past a fence's window (`fence_window`)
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
# synchronous standby holds neither; the enrollment commits as every write does.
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
# When this process's last read's acknowledgement started (monotonic); -inf once a read
# starts, until that read is acknowledged.
_acknowledged_at = -math.inf
_now = time.monotonic  # the seam the tests replace


def _reset_for_tests() -> None:
    global _holds, _loaded, _orgs, _cursor, _required, _swept_at, _acknowledged_at
    _holds = _loaded = _required = False
    _orgs, _cursor, _swept_at, _acknowledged_at = {}, 0, -math.inf, -math.inf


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


def skip_window() -> float:
    """How soon after the previous read's acknowledgement started a read may skip
    enrolling: one refresh and one statement timeout."""
    return settings.tenancy_mode_cache_s + settings.pg_statement_timeout_ms / 1000


def fence_window() -> float:
    """How old a reader row acknowledged below a writer's seq may be before the writer's
    fence passes it: the stale bound plus `skip_window`, so a read that skipped enrolling
    has its gate closed by then."""
    return settings.jwt_revocation_max_stale_seconds + skip_window()


async def enroll() -> None:
    """Write this process's reader row at seq 0, committed before the read, unless the
    previous read was acknowledged within `skip_window`; raise when it is not written,
    failing the read."""
    global _acknowledged_at
    # Monotonic time runs while the process is stopped, so a read that resumes after a
    # freeze enrolls even though the read before it was acknowledged.
    skip = _now() - _acknowledged_at < skip_window()
    _acknowledged_at = -math.inf  # set again only once this read is acknowledged
    if skip:
        return
    async with pg.transaction() as conn:
        await conn.execute(_ENROLL, str(process_identity()))


async def acknowledge() -> bool:
    """Record the seq this process has applied, after `apply`; False when not written."""
    global _acknowledged_at
    started = _now()  # no later than the row's `read_at`
    try:
        async with pg.transaction() as conn:
            await conn.execute(LOCAL_COMMIT)
            await conn.execute(_ACK, str(process_identity()), _cursor)
    except Exception as e:  # noqa: BLE001 — a failed acknowledgement fails the read, not the loop
        log.warning("org registry: acknowledgement not written: %s", e)
        return False
    _acknowledged_at = started
    return True


async def lookup(org: str) -> RegistryAnswer:
    """`org`'s row: from the map in a process that holds one, else one point read, refused
    (503) when Postgres cannot answer it. Off a cell, or for an org-free name, no row and
    not required: nothing is refused."""
    from server.core.cell import ORG_FREE

    if not settings.cell or org in ORG_FREE:
        return RegistryAnswer(None, required=False)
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
    """Delete reader rows a day old, at most once per `SWEEP_EVERY_S`, in a task apart from
    the heartbeat leader's beat that calls it."""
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

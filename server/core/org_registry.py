"""The org registry as a cell's processes see it: each holds the live rows of `loom.orgs`
in memory, reads the changes in its cell-state read and acknowledges them in
`loom.cell_readers`; a CLI reads the one row it needs. The fence argument is in
docs/architecture/cells.md, "The org registry".

With no router under the ClickHouse authority (`org_admins.local`) and auth on, every
process instead holds the orgs of the deployment's own directory (`loom.org_directory`)
that are not active, read again each `jwt_revocation_cache_ttl_seconds` and refused, as
the token state is, once older than `jwt_revocation_max_stale_seconds` (`local_states`).

A process that holds the registry also holds this cell's tenancy rows that are not `held`
(an org a move lists, `server.core.org_move`), loaded and read past the same cursor: every
write of a row's move state takes its `change_seq` under the same writer lock.

A worker pass takes an org's work only while the org is active here and no move lists it in
a state that refuses work: `work_refused` once before its pick reads, `takes_work` for every
item (the rule is in server/workers/registry.py).
"""

from __future__ import annotations

import contextvars
import dataclasses
import logging
import math
import time
from collections.abc import Callable, Collection, Iterable, Iterator
from datetime import datetime, timedelta
from typing import Any

from server.core import ch_params, election_fence, org_move, org_names, pg
from server.core.errors import BackendUnavailableError, caller_text
from server.core.listed_names import quoted_name
from server.core.polled_copy import PolledCopy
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

_MAX_SEQ = (
    "SELECT greatest((SELECT coalesce(max(change_seq), 0) FROM loom.orgs), "
    "(SELECT coalesce(max(change_seq), 0) FROM loom.tenancy))"
)
_REQUIRED = "SELECT EXISTS (SELECT 1 FROM loom.org_registry_state)"
_LOAD = (
    "SELECT org, state, legacy_name FROM loom.orgs WHERE state <> 'deleted' AND org > $1 "
    "ORDER BY org LIMIT $2"
)
# The tenancy rows a move lists, on the partial index of rows that are not `held`.
_LOAD_LISTED = (
    "SELECT org, state, peer_cell, peer_host, change_seq FROM loom.tenancy "
    "WHERE state <> 'held' AND org > $1 ORDER BY org LIMIT $2"
)
# Both tables' changes in one seq order: their seqs come from one sequence.
_DELTA = (
    "SELECT 'org' AS kind, org, state, legacy_name, change_seq, "
    "NULL::text AS peer_cell, NULL::text AS peer_host FROM loom.orgs WHERE change_seq > $1 "
    "UNION ALL SELECT 'tenancy', org, state, false, change_seq, peer_cell, peer_host "
    "FROM loom.tenancy WHERE change_seq > $1 ORDER BY change_seq LIMIT $2"
)
_ACK = (
    "INSERT INTO loom.cell_readers (participant, read_at, orgs_seq, window_s, quiet_s) "
    "VALUES ($1, now(), $2, $3, $4) ON CONFLICT (participant) DO UPDATE SET "
    "read_at = excluded.read_at, orgs_seq = excluded.orgs_seq, window_s = excluded.window_s, "
    "quiet_s = excluded.quiet_s"
)
_ENROLL = (
    "INSERT INTO loom.cell_readers (participant, read_at, orgs_seq, window_s, quiet_s) "
    "VALUES ($1, now(), 0, $2, $3) ON CONFLICT (participant) DO UPDATE SET "
    "read_at = excluded.read_at, orgs_seq = 0, window_s = excluded.window_s, "
    "quiet_s = excluded.quiet_s"
)
# The first org a move lists in a state that refuses a ClickHouse mutation of $1, for a
# process that holds no map; with $2 (a mutation of any org) also any org `FENCES_ANY`
# names.
_UNMUTABLE = (
    "SELECT org, state FROM loom.tenancy WHERE (org = ANY($1::text[]) "
    f"AND state NOT IN ({org_move.sql_list(org_move.MUTABLE)})) "
    f"OR ($2 AND state IN ({org_move.sql_list(org_move.FENCES_ANY)})) ORDER BY org LIMIT 1"
)
_ROW = (
    "SELECT EXISTS (SELECT 1 FROM loom.org_registry_state) AS required, "
    "(SELECT state FROM loom.orgs WHERE org = $1 AND state <> 'deleted') AS state"
)
_REFUSED = (
    "SELECT org FROM loom.orgs WHERE state <> 'deleted' AND state <> 'active' "
    "UNION SELECT org FROM loom.tenancy "
    f"WHERE state IN ({org_move.sql_list(org_move.REFUSES_WORK)}) ORDER BY org"
)
# A move's state change is a seq too: an org a pass left out while a move listed it is
# visited again once it is back to `held`.
_CHANGED = (
    "SELECT org FROM loom.orgs WHERE change_seq > $1 "
    "UNION SELECT org FROM loom.tenancy WHERE change_seq > $1"
)
_RETIRED_OF = "SELECT org FROM loom.orgs WHERE org = ANY($1::text[]) AND state = ANY($2::text[])"
_LOCAL_STATES = "SELECT org, state FROM loom.org_directory FINAL WHERE state != 'active'"
_LOCAL_CHANGED = (
    "SELECT DISTINCT org FROM loom.org_directory WHERE updated_at >= {at:DateTime64(3)}"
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
    loaded_legacy: frozenset[str]  # the first read's live orgs marked legacy_name
    cursor: int  # the `change_seq` that `rows` start after
    rows: list[Any]  # the rows changed past either table's cursor, in seq order
    required: bool  # whether the registry is required
    # The first read's tenancy rows that are not `held`, with each row's seq; None after it.
    listed: dict[str, tuple[org_move.Listing, int]] | None = None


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
_legacy: set[str] = set()  # the live orgs marked legacy_name, which have no org host
_cursor = 0
_required = False
_swept_at = -math.inf
# When this process's last read's acknowledgement started (monotonic); -inf once a read
# starts, until that read is acknowledged.
_acknowledged_at = -math.inf
_now = time.monotonic  # the seam the tests replace
# The tenancy rows a move lists (not `held`), and for each in a state that refuses a
# ClickHouse mutation the seq of the change that took it there.
_listed: dict[str, org_move.Listing] = {}
_fenced_at: dict[str, int] = {}
# Called with the orgs whose listing a read changed, after it is applied.
_listing_listeners: list[Callable[[set[str]], None]] = []
# The worker of the pass this task runs, and the orgs with no live row it has warned of.
_pass: contextvars.ContextVar[tuple[str, set[str]] | None] = contextvars.ContextVar(
    "loom_org_registry_pass", default=None
)


async def _read_local_states() -> dict[str, str]:
    from server.core.ch import get_client, sequential_reads

    # A change made on another replica a moment ago is read here.
    with sequential_reads():
        rows = await get_client().query_all(_LOCAL_STATES)
    return {str(r["org"]): str(r["state"]) for r in rows}


# The orgs of the deployment's own directory that are not active, as this process last read
# them (`local_states`).
_local = PolledCopy("org directory states", _read_local_states, log)


def gates_locally() -> bool:
    """Whether this process refuses the orgs its deployment's own directory suspended: no
    router under the ClickHouse authority, with auth on (with auth off no org op runs)."""
    from server.core import org_admins

    return org_admins.local() and settings.auth_actually_required()


async def local_states() -> dict[str, str]:
    """The orgs of the deployment's own directory that are not active, and their states;
    refused (503) when this process's copy is older than the stale bound or was never
    read, as an unread revocation list refuses."""
    states = await _local.get(
        refresh_s=settings.jwt_revocation_cache_ttl_seconds,
        max_stale_s=settings.jwt_revocation_max_stale_seconds,
    )
    if states is None:
        raise BackendUnavailableError(
            "this deployment could not read its org directory lately: retry",
            operation="org_registry",
        )
    return states


def note_local_change() -> None:
    """A state was written here: the next read of this process's copy reads it."""
    _local.note_change()


def _reset_for_tests() -> None:
    global _holds, _loaded, _orgs, _legacy, _cursor, _required, _swept_at, _acknowledged_at
    _holds = _loaded = _required = False
    _orgs, _legacy, _cursor, _swept_at, _acknowledged_at = {}, set(), 0, -math.inf, -math.inf
    _listed.clear()
    _fenced_at.clear()
    _local._reset_for_tests(None, read_age_s=None, due_in_s=0)


def hold() -> None:
    """This process serves on a cell: its cell-state reads load the map and acknowledge."""
    global _holds
    _holds = True


def holds() -> bool:
    return _holds


async def _load(conn: Any) -> tuple[dict[str, str], frozenset[str], int]:
    """Every live row, those marked legacy, and the cursor: the largest `change_seq` read
    before the pages. A write that lands between two pages has a larger seq, so the next
    delta delivers it, while a cursor taken from the pages could pass a write to a row
    already read."""
    cursor = int(await conn.fetchval(_MAX_SEQ))
    orgs: dict[str, str] = {}
    legacy: set[str] = set()
    after = ""
    while True:
        rows = await conn.fetch(_LOAD, after, PAGE)
        for r in rows:
            orgs[r["org"]] = r["state"]
            if r["legacy_name"]:
                legacy.add(r["org"])
        if len(rows) < PAGE:
            break
        after = rows[-1]["org"]
    return orgs, frozenset(legacy), cursor


async def _load_listed(conn: Any) -> dict[str, tuple[org_move.Listing, int]]:
    """Every tenancy row that is not `held`, after the cursor `_load` took: a row written
    since has a larger seq, so the next delta delivers it too."""
    listed: dict[str, tuple[org_move.Listing, int]] = {}
    after = ""
    while True:
        rows = await conn.fetch(_LOAD_LISTED, after, PAGE)
        for r in rows:
            listed[r["org"]] = (_listing(r), int(r["change_seq"]))
        if len(rows) < PAGE:
            return listed
        after = rows[-1]["org"]


def _listing(r: Any) -> org_move.Listing:
    return org_move.Listing(str(r["state"]), r["peer_cell"] or "", r["peer_host"] or "")


async def read(conn: Any) -> RegistryRead:
    """The registry's part of a cell-state read, on its transaction: the load on the
    first read, then the rows past the cursor."""
    loaded, legacy, cursor = (None, frozenset(), _cursor) if _loaded else await _load(conn)
    listed = None if _loaded else await _load_listed(conn)
    rows: list[Any] = []
    after = cursor
    while True:
        page = await conn.fetch(_DELTA, after, PAGE)
        rows.extend(page)
        if len(page) < PAGE:
            break
        after = page[-1]["change_seq"]
    required = bool(await conn.fetchval(_REQUIRED))
    return RegistryRead(loaded, legacy, cursor, rows, required, listed)


def apply(found: RegistryRead) -> None:
    """Install what a read found once its transaction committed; `cell.refresh` runs one
    read at a time. A deleted row leaves the map, and a tenancy row back to `held` the
    listing."""
    global _orgs, _legacy, _cursor, _required, _loaded
    before = dict(_listed)
    if found.loaded is not None:
        _orgs, _legacy, _cursor = found.loaded, set(found.loaded_legacy), found.cursor
        _loaded = True
        log.info("org registry: %d live orgs loaded at change_seq %d", len(_orgs), _cursor)
    if found.listed is not None:
        _listed.clear()
        _fenced_at.clear()
        for org, (listing, seq) in found.listed.items():
            _list(org, listing, seq)
    for r in found.rows:
        if r.get("kind") == "tenancy":
            _list(r["org"], _listing(r), int(r["change_seq"]))
        elif r["state"] == "deleted":
            _orgs.pop(r["org"], None)
            _legacy.discard(r["org"])
        else:
            _orgs[r["org"]] = r["state"]
            if r["legacy_name"]:
                _legacy.add(r["org"])
            else:
                _legacy.discard(r["org"])
        _cursor = int(r["change_seq"])
    _required = found.required
    changed = {org for org in before.keys() | _listed.keys() if before.get(org) != _listed.get(org)}
    if changed:
        for listener in _listing_listeners:
            listener(changed)


def _list(org: str, listing: org_move.Listing, seq: int) -> None:
    """Install one tenancy row: a `held` row leaves the listing."""
    if listing.state == org_move.HELD:
        _listed.pop(org, None)
    else:
        _listed[org] = listing
    if listing.state in org_move.MUTABLE:
        _fenced_at.pop(org, None)
    else:
        _fenced_at.setdefault(org, seq)


def on_listing_change(listener: Callable[[set[str]], None]) -> None:
    """Call `listener` with the orgs whose listing a read changed (appeared, changed state
    or peer, or went back to `held`), once the read is applied."""
    _listing_listeners.append(listener)


def listing(org: str) -> org_move.Listing | None:
    """`org`'s tenancy row as this process last read it, when a move lists it (not `held`);
    None otherwise, and in a process that holds no registry."""
    return _listed.get(org)


def check_mutation(orgs: Collection[str]) -> None:
    """`ch.mutate_org`'s check of an attempt, from this process's last read: 503 while the
    cell gate is shut, 503 `ORG_MOVING` for an org not `MUTABLE` (for `ANY_ORG`, while any
    org is in `FENCES_ANY`). A process that holds no registry reads the rows instead
    (`check_mutation_read`)."""
    from server.core import cell
    from server.core.errors import OrgMovingError

    if reason := cell.gate_reason():
        raise BackendUnavailableError(
            f"this cell sends no mutation now: {reason}", operation="org_registry"
        )
    for org in sorted(_listed):
        state = _listed[org].state
        if (org in orgs and state not in org_move.MUTABLE) or (
            org_move.ANY_ORG in orgs and state in org_move.FENCES_ANY
        ):
            raise OrgMovingError(org, state)


async def check_mutation_read(orgs: Collection[str]) -> None:
    """`check_mutation` for a process that holds no registry (a CLI): one read of the rows
    of `orgs` that refuse a mutation."""
    from server.core.errors import OrgMovingError

    named = sorted(o for o in orgs if o != org_move.ANY_ORG)
    try:
        row = await pg.fetchrow(_UNMUTABLE, named, org_move.ANY_ORG in orgs)
    except Exception as e:  # re-raised as 503: an unread tenancy refuses, never mutates
        raise BackendUnavailableError(
            f"this cell cannot read its tenancy rows: {caller_text(e)}", operation="org_registry"
        ) from e
    if row is not None:
        raise OrgMovingError(str(row["org"]), str(row["state"]))


def acknowledged_seq() -> int:
    """The seq this process acknowledges: its cursor, but below the change that fenced an
    org a `ch.mutate_org` call of this process may still be mutating, so an acknowledgement
    at or past that change means no such mutation is in flight."""
    busy = org_move.in_flight()
    if not busy:
        return _cursor
    every = org_move.ANY_ORG in busy
    fenced = [
        seq
        for org, seq in _fenced_at.items()
        if org in busy or (every and _listed[org].state in org_move.FENCES_ANY)
    ]
    return min([_cursor, *(seq - 1 for seq in fenced)])


def window_s() -> float:
    """The window this process writes on its reader row: how old the row may be before a
    move's seal passes it unacknowledged (`fence_window`), plus the longest a ClickHouse
    mutation it sent may still run (`ch.write_limit_s`). Each row carries its writer's own
    settings, whatever the mover's are."""
    from server.core import ch

    return fence_window() + ch.write_limit_s()


def skip_window() -> float:
    """How soon after the previous read's acknowledgement started a read may skip
    enrolling: one refresh and one statement timeout."""
    return settings.tenancy_mode_cache_s + settings.pg_statement_timeout_ms / 1000


def quiet_s() -> float:
    """How long this process may leave its reader row unwritten while it keeps reading,
    written on the row: two cache periods and the 20 Postgres steps of one failed refresh
    and the enrolments around it, each within the pool's command timeout."""
    # From the row an enrolment writes at its BEGIN to the next enrolment's BEGIN: the
    # enrolment's statement and COMMIT (2); the read's connection, BEGIN, RESET ALL, the
    # state row, one delta page, the required flag and COMMIT (8); the acknowledgement's
    # connection, BEGIN, LOCAL_COMMIT, the statement that fails, its rollback and the
    # release (7); the next enrolment's connection and BEGIN (3). A connection is two
    # waits: a place, then the pool's connection. One cache period is the loop's wait; the
    # other covers a refresh that skips its enrolment, which starts within a cache period
    # and a statement timeout of the acknowledgement before it (`skip_window`).
    return 2 * settings.tenancy_mode_cache_s + 20 * pg.command_timeout_s()


@dataclasses.dataclass(frozen=True)
class Unacknowledged:
    """A reader row a writer's fence still waits on: it acknowledges a seq below the
    writer's, and it is younger than its own window (None: a build that writes none). Its
    `quiet_s` is its writer's `quiet_s()`, 0 where the row records none."""

    participant: str
    orgs_seq: int
    age_s: float
    window_s: float | None
    quiet_s: float


# The rows below $1 younger than their writer's window, on this Postgres's clock; a row with
# no window (an earlier build's) counts while it is younger than a day.
_UNACKNOWLEDGED = (
    "SELECT participant, orgs_seq, window_s, coalesce(quiet_s, 0) AS quiet_s, "
    "extract(epoch FROM now() - read_at)::float8 AS age_s FROM loom.cell_readers "
    "WHERE orgs_seq < $1 AND read_at > now() - make_interval(secs => "
    f"coalesce(window_s, {READER_ROW_DAYS * 86400})) ORDER BY participant"
)


async def unacknowledged(conn: Any, seq: int) -> list[Unacknowledged]:
    """The registry's fence, read on `conn`, in its transaction when it has one: every
    process of the cell that may still act on a read from before the change at `seq`.
    Each process acknowledges the seq it applied (`acknowledge`), below a change that
    fenced an org it may still be mutating; one that stopped acknowledging counts until its
    row is older than the window it wrote (`window_s`), by when its gate has closed and
    whatever it sent has ended."""
    rows = await conn.fetch(_UNACKNOWLEDGED, seq)
    return [
        Unacknowledged(
            str(r["participant"]),
            int(r["orgs_seq"]),
            float(r["age_s"]),
            None if r["window_s"] is None else float(r["window_s"]),
            float(r["quiet_s"]),
        )
        for r in rows
    ]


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
        await conn.execute(_ENROLL, str(process_identity()), window_s(), quiet_s())


async def acknowledge() -> bool:
    """Record the seq this process has applied, after `apply`; False when not written."""
    global _acknowledged_at
    started = _now()  # no later than the row's `read_at`
    try:
        async with pg.transaction() as conn:
            await conn.execute(LOCAL_COMMIT)
            await conn.execute(
                _ACK, str(process_identity()), acknowledged_seq(), window_s(), quiet_s()
            )
    except Exception as e:  # noqa: BLE001 — a failed acknowledgement fails the read, not the loop
        log.warning("org registry: acknowledgement not written: %s", e)
        return False
    _acknowledged_at = started
    return True


async def lookup(org: str) -> RegistryAnswer:
    """`org`'s row: from the map in a process that holds one, else one point read, refused
    (503) when Postgres cannot answer it. Off a cell, or for an org-free name, no row and
    not required: nothing is refused, but an org the deployment's own directory does not
    hold active (`gates_locally`)."""
    from server.core.cell import ORG_FREE

    if org in ORG_FREE:
        return RegistryAnswer(None, required=False)
    if not settings.cell:
        state = (await local_states()).get(org) if gates_locally() else None
        return RegistryAnswer(state, required=False)
    if _loaded:
        return RegistryAnswer(_orgs.get(org), _required)
    return await _read_row(org)


def org_host_org(org: str) -> bool:
    """Whether this cell serves `org`'s host, from the map alone: a live row (not deleted)
    not marked legacy_name. False until the first read has loaded the map, and for an org
    with no row, which a router does not route either. Its state is judged later, as for
    any request of the org."""
    return _loaded and org in _orgs and org not in _legacy


async def work_refused() -> list[str] | None:
    """The sorted orgs a pass's picks leave out: suspended or deleting, never deleted
    (`takes_work` refuses those), and on a cell every org a move lists `moving`, `sealed`,
    `moved` or `incoming`; None while this process may pick nothing."""
    if not settings.cell:
        if not gates_locally():
            return []
        try:
            states = await local_states()
        except BackendUnavailableError:
            return None
        return sorted(org for org, state in states.items() if state != org_names.DELETED)
    if _holds:
        if gate_shut():
            return None
        refused = {org for org, state in _orgs.items() if state != "active"}
        refused |= {org for org, found in _listed.items() if found.state in org_move.REFUSES_WORK}
        return sorted(refused)
    try:
        rows = await pg.fetch(_REFUSED)
    except Exception as e:  # re-raised as 503: an unread registry refuses, never serves
        raise BackendUnavailableError(
            f"this cell cannot read its org registry: {caller_text(e)}",
            operation="org_registry",
        ) from e
    return [r["org"] for r in rows]


def retired(org: str) -> bool:
    """Whether this process last read `org` deleting or deleted: on a cell, a `deleting`
    row or no row in a required registry; with no router, in its copy of the directory."""
    if not settings.cell:
        return (_local.in_hand() or {}).get(org) in org_names.RETIRED
    if not _loaded:
        return False
    state = _orgs.get(org)
    return state == org_names.DELETING or (state is None and _required)


async def retired_of(orgs: Collection[str]) -> set[str]:
    """Of `orgs`, those deleting or deleted: on a cell by their rows in `loom.orgs`, where a
    deleted org keeps its row while it leaves this process's map, so an org with no row is
    neither; elsewhere as `retired` judges each."""
    if not settings.cell:
        return {org for org in orgs if retired(org)}
    rows = await pg.fetch(_RETIRED_OF, sorted(orgs), list(org_names.RETIRED))
    return {r["org"] for r in rows}


def takes_work(org: str, refused: Collection[str] | None) -> bool:
    """Whether a pass may act on an item of `org` now; never while `refused` is None."""
    from server.core.cell import ORG_FREE

    if refused is None:
        return False
    if org in ORG_FREE:
        return True
    if not settings.cell:
        return org not in refused and not retired(org)  # the list leaves out a deleted org
    if not _holds:
        return org not in refused
    if gate_shut():
        return False
    if fenced(org):
        return False
    answer = RegistryAnswer(_orgs.get(org), _required)
    if answer.missing:
        _warn_missing(org)
    return answer.admits


def gate_shut() -> bool:
    """Whether `takes_work` refuses orgs now because the cell gate is shut, not for their
    state: a pass that walks a cursor holds it rather than step past them."""
    from server.core import cell

    return bool(settings.cell and _holds and cell.gate_reason())


def work_seq() -> int:
    """The `change_seq` of the rows a pass here judges orgs by (`takes_work`): on a cell,
    that of this process's map, which only grows; 0 elsewhere, which every row is past."""
    return _cursor if settings.cell and _holds else 0


async def changed_since(seq: int, at: datetime) -> list[str]:
    """The orgs whose row may have changed since a pass judged orgs at `seq` (`work_seq`)
    and at `at`: on a cell, the rows written past `seq`; with no router, the directory rows
    written since `at` less the stale bound of the copy a pass judges by (`local_states`);
    none elsewhere, where no org is refused."""
    if settings.cell:
        return [r["org"] for r in await pg.fetch(_CHANGED, seq)]
    if not gates_locally():
        return []
    from server.core.ch import get_client, sequential_reads

    stale = timedelta(seconds=settings.jwt_revocation_max_stale_seconds)
    # A change made on another replica a moment ago is read here.
    with sequential_reads():
        rows = await get_client().query_all(_LOCAL_CHANGED, params={"at": at - stale})
    return [str(r["org"]) for r in rows]


def taken[T](
    items: Iterable[T], refused: Collection[str] | None, org_of: Callable[[T], str]
) -> Iterator[T]:
    """Each item whose org `takes_work`, checked as the caller iterates; none when
    `refused` is None (the cell gate is shut)."""
    for item in items:
        if takes_work(org_of(item), refused):
            yield item


def begin_pass(worker: str) -> contextvars.Token[tuple[str, set[str]] | None]:
    """Bind `worker`'s pass to the current task, for `takes_work`'s warnings; the token
    `end_pass` takes."""
    return _pass.set((worker, set()))


def end_pass(token: contextvars.Token[tuple[str, set[str]] | None]) -> None:
    """Unbind the pass `begin_pass` bound."""
    _pass.reset(token)


def clear_pass() -> None:
    """Unbind any pass bound to the current task, for a caller that kept no token."""
    _pass.set(None)


def _warn_missing(org: str) -> None:
    """One warning per org per pass for an item of an org with no live row: rows a deleted
    org left, which only `loom org erase` removes."""
    bound = _pass.get()
    worker, warned = bound if bound is not None else ("-", set())
    if org in warned:
        return
    warned.add(org)
    log.warning("%s: refused an item of org %r, which has no live registry row", worker, org)


def pg_refused_sql(column: str, param: int) -> str:
    """A Postgres pick's term that leaves out the orgs `work_refused` listed (bound as
    `$param`, a text array) and every deleted org, by a lookup on `loom.orgs`'s key."""
    return (
        f"{column} <> ALL(${param}::text[]) AND NOT EXISTS (SELECT 1 FROM loom.orgs o "
        f"WHERE o.org = {column} AND o.state = 'deleted')"
    )


def fenced(org: str) -> bool:
    """Whether this process's last read lists `org` in a state that refuses work
    (`org_move.REFUSES_WORK`): a sweep that walks orgs one at a time passes it by."""
    found = _listed.get(org)
    return found is not None and found.state in org_move.REFUSES_WORK


def pg_unfenced_sql(column: str) -> str:
    """A cell-wide sweep's term that leaves out the orgs a move lists in a state that
    refuses work (`org_move.REFUSES_WORK`): there the store's fence would fail the sweep's
    whole statement on one of their rows. A sweep that reads its rows before it deletes them
    puts the term in both statements: an org fenced between the two would fail the delete.
    `column` is qualified by its table or alias, so the term cannot read it as the tenancy
    row's own `org`."""
    if "." not in column:
        raise ValueError(f"a qualified column, not {column!r}")
    states = org_move.sql_list(org_move.REFUSES_WORK)
    return (
        f"NOT EXISTS (SELECT 1 FROM loom.tenancy moved_t WHERE moved_t.state IN ({states}) "
        f'AND moved_t.org = {column} COLLATE "C")'
    )


def ch_refused_sql(
    column: str, refused: Collection[str], params: dict[str, Any], name: str = "refused"
) -> str:
    """A ClickHouse pick's term, ' AND ...', that leaves out the orgs in `refused`; '' when
    it is empty. One parameter per form field's worth (`ch_params.chunks`), so the term
    binds however many orgs are suspended."""
    terms = []
    for n, some in enumerate(ch_params.chunks(sorted(refused))):
        key = f"{name}{n or ''}"
        params[key] = some
        terms.append(f"{column} NOT IN {{{key}:Array(String)}}")
    return "".join(f" AND {t}" for t in terms)


async def _read_row(org: str) -> RegistryAnswer:
    try:
        row = await pg.fetchrow(_ROW, org)
    except Exception as e:  # re-raised as 503: an unread registry refuses, never serves
        raise BackendUnavailableError(
            f"this cell cannot read its org registry for org {quoted_name(org)}: {caller_text(e)}",
            operation="org_registry",
        ) from e
    return RegistryAnswer(row["state"], bool(row["required"]))


async def required(conn: Any) -> bool:
    """Whether the registry is required, on `conn` (a CLI's own session)."""
    return bool(await conn.fetchval(_REQUIRED))


def sweep_readers(term: election_fence.Term) -> None:
    """Delete reader rows a day old, at most once per `SWEEP_EVERY_S`, in a task apart from
    the heartbeat leader's beat that calls it, fenced by `term`, the beat's."""
    global _swept_at
    if not _holds or time.monotonic() - _swept_at < SWEEP_EVERY_S:
        return
    _swept_at = time.monotonic()
    from server.core.background import create_deferred_task

    create_deferred_task(_sweep(term), name="cell-reader-sweep")


async def _sweep(term: election_fence.Term) -> None:
    try:
        with election_fence.bound(term):
            async with election_fence.transaction() as conn:
                await conn.execute(LOCAL_COMMIT)
                await conn.execute(_SWEEP_READERS)
    except election_fence.TermEnded:
        log.info("cell reader sweep skipped: the beat's term has ended")
    except Exception as e:  # noqa: BLE001 — a later sweep retries
        log.warning("cell reader sweep failed: %s", e)

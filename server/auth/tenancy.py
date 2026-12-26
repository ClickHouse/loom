"""The tenancy check: a cell serves only the orgs it holds (docs/architecture/cells.md,
"The tenancy check and placement").

The transports call `acted_for_and_held` for the org a verified call acts in, before
anything is written: it draws the call's write deadline (`server.core.write_deadline`),
then checks the subject the token acts for (`authz.check_acted_for`) on every deployment,
then the cell (`ensure_held`). Only callers with no verified principal (the sign-ups, the
agent claim, JIT sign-in, the CLI) call `ensure_held` alone, and `authz._check_restricted`,
which runs after the gate's acted-for check. A route that admits only an org the cell
holds (`is_held`) and then writes for it calls `check_registry` too. A request route that
calls either alone draws the deadline first itself; the CLI, a worker and
`code_answers.connection_binding`, which admits no call, draw none. With `LOOM_CELL`
unset, under the ClickHouse authority with auth on, `ensure_held` refuses only an org the
deployment's own directory suspended (403 `ORG_SUSPENDED`). With `LOOM_CELL` set, it
decides:

- a principal that may not act in the org (a token of another org) is refused first,
  as the gate would refuse it, so it records, places and learns nothing;
- the org registry (`server.core.org_registry`) refuses an org whose row is not
  `active` (403 `ORG_SUSPENDED`), for every caller, a call with no principal included.
  Once the registry is required, an org with no row (404 `ORG_NOT_FOUND`) is refused only
  where this cell would serve, record or place it, so another cell's org still answers
  `WRONG_CELL`;
- an org a move lists (its tenancy row is not `held`, `server.core.org_move`) is answered by
  its row's state before any cache, in a process that holds the registry: served while
  `draining` (but a call that starts work the drain waits for, `batch`) and `moving` (reads
  and revocations only), 503 `ORG_MOVING` while `sealed`, and 409 `WRONG_CELL` naming the
  peer cell and host once `moved` or while `incoming`. A process that holds none (a CLI)
  counts only a `held` row as held; the store's fence and the mutation check refuse what it
  would write of a fenced org;
- an org the cell holds (a `held` tenancy row, or one this process has already seen
  held and no move lists since) passes with no further read;
- in `recording` (the first cell before its attach finishes) the org is recorded by
  one statement that inserts its row only while the mode is still `recording`, and only
  while the directory answers that this cell is `attaching` (`server.core.cell_router`);
  while it is unreadable or answers anything else, a new org answers 503 and the orgs the
  cell holds keep serving; a new org longer than `cell.ORG_MAX_BYTES` answers 422 and is
  never recorded;
- in `enforced`, a principal scoped to the org asks the router to place it (insert,
  then read the winner back): placed here, the cell writes its row and serves; placed
  elsewhere, the call answers 409 `WRONG_CELL` and nothing is written. A platform or
  `*`-org principal, or a call with no principal, never places an org: it answers 409
  `WRONG_CELL`, or 503 on a first cell whose directory answers `attaching` or cannot be
  read before it has read `serving`. A failed placement call answers 503, and the
  router's refusal of a new org past the length limit answers 422.
"""

from __future__ import annotations

import asyncio
import contextlib
import contextvars
import functools
import logging
import time
from collections.abc import Callable, Coroutine
from typing import TYPE_CHECKING, Any, NoReturn

from server.core import cell, cell_router, org_move, org_registry, write_deadline
from server.core.cell import ORG_FREE, TENANCY_ADD
from server.core.errors import (
    BackendUnavailableError,
    CellFullError,
    DirectoryReconcilingError,
    DomainClaimedError,
    NotFoundError,
    OrgDeleteGraceError,
    OrgExistsError,
    OrgMovingError,
    OrgNameRetiredError,
    OrgNotFoundError,
    OrgNotSuspendedError,
    OrgSuspendedError,
    OwnerClaimSpentError,
    PreconditionFailedError,
    TenancyRefusedError,
    ValidationError,
    WrongCellError,
    caller_text,
)
from server.core.listed_names import quoted_name
from server.core.logging_config import log_value
from server.core.ttl_cache import TtlCache
from server.settings import settings

if TYPE_CHECKING:
    import httpx

    from server.auth.jwt import AuthorizationClaims

log = logging.getLogger(__name__)


# Orgs this process has seen held. A cell-state read that finds an org's move listing
# changed evicts it (`_evict`), as from the two caches below.
_held: set[str] = set()
# Orgs the router answered are placed in another cell, and where, for
# LOOM_TENANCY_MODE_CACHE_S: a move changes a placement, so a client calling the wrong cell
# costs one router call a window. Past the cap the least recently used is forgotten.
_elsewhere: TtlCache[str, str] = TtlCache(
    lambda: settings.tenancy_mode_cache_s, name="auth.tenancy_elsewhere", maxsize=10_000
)
# Orgs `is_held` read as not held, and when (monotonic): read again after
# LOOM_TENANCY_MODE_CACHE_S, so a caller acting in another org reads it once a window.
_not_held: TtlCache[str, float] = TtlCache(
    lambda: settings.tenancy_mode_cache_s, name="auth.tenancy_not_held", maxsize=10_000
)
# Orgs an early read found with no row in the required registry, and when (monotonic):
# for LOOM_TENANCY_MODE_CACHE_S a call naming one answers 404 with no early read, so the
# callers of a deleted org cost one read a window, not one each. The map, refreshed as
# often, still serves an org created since. Tombstones stay out of the map: they only grow.
_absent: TtlCache[str, float] = TtlCache(
    lambda: settings.tenancy_mode_cache_s, name="auth.tenancy_absent", maxsize=10_000
)
# The placement call, and the placement read, running in this process for each org:
# requests arriving together for one org share one router call.
_placing: dict[str, asyncio.Task[tuple[str, str]]] = {}
_placement_reads: dict[str, asyncio.Task[str | None]] = {}

_HOLDS = "SELECT 1 FROM loom.tenancy WHERE org = $1 AND state = 'held'"
# The states in which this cell serves an org a move lists.
_SERVED = frozenset({"draining", "moving"})
# The request paths that only take access away, served while an org's writes are fenced.
# The store's fence passes their writes there (schemas/pg_migrations/175_org_move.sql),
# and refuses the widening a call of them may also ask for (a model-call switch-on).
REVOCATIONS = frozenset(
    {
        "/v1/grants.revoke",
        "/v1/delegation.revoke",
        "/v1/delegation.admin_consent.revoke",
        "/v1/admin/revoke_subject",
        "/v1/admin/bots.disable",
        "/v1/admin/sso.unlink",
        "/v1/me/service_accounts.revoke",
        "/v1/org.scim.revoke",
        "/v1/org.set_model_calls",
        "/oauth/revoke",
    }
)
# The SCIM calls that only take access away, by method and path prefix: a group's removal
# or change, whose added members and new name the store's fence refuses. A person's
# deactivation writes `scim_users`, which the fence does not pass, so it waits for the move.
SCIM_REVOCATIONS = (
    ("PATCH", "/scim/v2/Groups/"),
    ("DELETE", "/scim/v2/Groups/"),
)
# Records the org only while the mode is `recording`; the mode row is read FOR SHARE, so
# attach's write of `enforced` waits for a running insert and a later insert reads it. The
# lock is held to the insert's commit, a round trip of the writer's own: a writer that stalls
# before it holds attach's write back until Postgres ends its idle transaction
# (`pg.idle_timeout_ms`).
_RECORD = (
    "INSERT INTO loom.tenancy (org) SELECT $1::text FROM loom.tenancy_mode "
    "WHERE mode = 'recording' FOR SHARE ON CONFLICT (org) DO NOTHING RETURNING 1"
)
_HELD = "SELECT org FROM loom.tenancy WHERE state = 'held'"


def _evict(orgs: set[str]) -> None:
    """Forget what this process cached of `orgs`, whose move listing a read changed: the
    next call reads each again."""
    for org in orgs:
        _held.discard(org)
        _elsewhere.pop(org)
        _not_held.pop(org)


org_registry.on_listing_change(_evict)


def call_class(path: str, method: str = "POST") -> str:
    """How `ensure_held` judges a call to `path` for an org a move lists: `narrows` for a
    revocation, `batch` for an op that starts work a move's drain waits for (an import, a
    bulk load, a source's ingestion: any op not `interactive`), `read` for a read-only op or
    any other GET, and `write` for every other call. A job an interactive op enqueues is
    refused by the store's fence while the org drains."""
    from server.operations.registry import OPERATIONS_BY_NAME

    if path in REVOCATIONS or any(
        method == m and path.startswith(prefix) for m, prefix in SCIM_REVOCATIONS
    ):
        return "narrows"
    op = OPERATIONS_BY_NAME.get(path.removeprefix("/v1/")) if path.startswith("/v1/") else None
    if op is None:
        return "read" if method in ("GET", "HEAD") else "write"
    if op.criticality != "interactive" or op.ingest:
        return "batch"
    return "read" if op.read_only else "write"


# The class of the call this task serves (`call_class`), set by the transport before its
# tenancy check (`serving`), so a check a handler makes for another org judges the same
# call; a check outside any call counts as a write.
_call: contextvars.ContextVar[str] = contextvars.ContextVar("loom_tenancy_call", default="write")


def serving(call: str) -> None:
    """Judge the rest of this task's tenancy checks as a call of class `call`."""
    _call.set(call)


def unrecorded(org: str) -> bool:
    """Whether this task's call runs without an idempotency record filed under `org`: a
    revocation while a move fences the org's writes, where the store refuses the record. A
    revocation applied again is the same revocation."""
    listed = org_registry.listing(org)
    return listed is not None and listed.state == "moving" and _call.get() == "narrows"


async def held_orgs() -> list[str]:
    """Every org this cell holds, one for each `held` `loom.tenancy` row: an org with no
    namespace yet and a deleted org, whose row is kept, among them. No org, and no read,
    with `LOOM_CELL` unset. Read on every call, since `_held` knows only the orgs this
    process has served and a list read once misses an org recorded since. A read that
    fails raises."""
    if not settings.cell:
        return []
    from server.core import pg

    return [str(row["org"]) for row in await pg.fetch(_HELD)]


def attributable(org: str) -> bool:
    """Whether a request row may name `org`: never a deleting or deleted org, and on a cell
    only an org this process has seen held, or one a move lists that this cell still serves."""
    if org in ORG_FREE:
        return True
    if org_registry.retired(org):
        return False
    if not settings.cell:
        return True
    if (listed := org_registry.listing(org)) is not None:
        return listed.state in _SERVED
    return org in _held


async def is_held(org: str, *, unread_raises: bool = False) -> bool:
    """Whether this cell holds `org`, read from its row on a cache miss, placing and
    recording nothing; an unread row counts as not held (with `unread_raises`, raises the
    cell check's 503), and a not-held answer may be up to LOOM_TENANCY_MODE_CACHE_S old. An
    org a move lists is held while this cell still serves it (`draining`, `moving`), and an
    org known placed elsewhere is not held, with no read."""
    if not settings.cell or org in ORG_FREE:
        return True
    if (listed := org_registry.listing(org)) is not None:
        return listed.state in _SERVED
    if org in _held:
        return True
    if org in _elsewhere:
        return False
    if _read_lately(_not_held, org):
        return False
    from server.core import pg

    try:
        held = bool(await pg.fetchval(_HOLDS, org))
    except Exception as e:  # not known held: the caller does nothing for it, or answers 503
        if unread_raises:
            raise _unread(org, e) from e
        log.warning("tenancy: %s unread: %s", log_value(org), log_value(e))
        return False
    if held:
        _held.add(org)
        _not_held.pop(org)
    else:
        _note_read(_not_held, org)
    return held


def _read_lately(reads: TtlCache[str, float], org: str) -> bool:
    """Whether `reads` noted `org` within the last LOOM_TENANCY_MODE_CACHE_S."""
    read_at = reads.get(org)
    return read_at is not None and time.monotonic() - read_at < settings.tenancy_mode_cache_s


def _note_read(reads: TtlCache[str, float], org: str) -> None:
    """Note `org` as read now."""
    reads.put(org, time.monotonic())


async def check_registry(org: str) -> None:
    """For a route that admits an org with `is_held`: refuse it as `ensure_held` refuses an
    org this cell holds (403, 404, or 503 when the registry cannot be read)."""
    await _require_admitted(org, await org_registry.lookup(org))


def scoped_to(auth: AuthorizationClaims | None, org: str) -> bool:
    """Whether a verified principal is scoped to `org`: its token's own org. A
    platform or `*`-org principal acts in orgs the cell holds and places none."""
    from server.operations.base import Role

    if auth is None or auth.org != org or org in ORG_FREE:
        return False
    return not auth.has_role(Role.PLATFORM_ADMIN)


async def acted_for_and_held(
    org: str | None, auth: AuthorizationClaims | None, *, principal: bool = True
) -> None:
    """The op gate's order for a call in `org`: the subject `auth` acts for
    (`authz.check_acted_for`), then this cell's check (`ensure_held`), so a refused subject
    learns nothing of where the org is placed, and places or records nothing for it.
    `principal=False` checks the cell with no principal, as for a sign-up: the org is
    recorded or refused, never placed. The call's write deadline is drawn first, so never
    after the check that admits it (`server.core.write_deadline`)."""
    from server.auth.authz import check_acted_for

    write_deadline.start()
    await check_acted_for(auth, org)
    await ensure_held(org, auth if principal else None)


def refused_because(e: PermissionError, auth: AuthorizationClaims | None) -> str:
    """Why `acted_for_and_held` refused `auth`, for the caller, read from the refusal's
    kind rather than its text."""
    from server.auth import authz

    if isinstance(e, authz.ActedForRefused):
        return "the subject this token acts for is refused there"
    return authz.unwielded_note("the token is for another org", authz.wielding_admits(auth), auth)


async def ensure_held(org: str | None, auth: AuthorizationClaims | None) -> None:
    """Pass when this cell holds `org`, recording or placing it as the mode allows. An org a
    move lists is answered by its row's state and the class of the call this task serves
    (`serving`), before any cache or the registry (`_answer_listed`). Raise
    `PermissionError` (403) first for a principal that may not act in the org,
    `OrgSuspendedError` (403) for an org whose registry row is not active,
    `OrgNotFoundError` (404) for one the required registry has no row for that this cell
    holds or would record or place, `WrongCellError` (409) for another cell's org,
    `ValidationError` (422) for a new org longer than `cell.ORG_MAX_BYTES`,
    `BackendUnavailableError` (503) when the cell cannot tell, `TenancyRefusedError` (503,
    not retried) when the `loom.tenancy` guard refuses its row because this process's
    sessions lost the marker. Nothing is written for an org refused. With `LOOM_CELL` unset
    only an org the deployment's own directory suspended is refused
    (`org_registry.gates_locally`)."""
    if org is None or org in ORG_FREE:
        return
    if not settings.cell:
        return await _refuse_suspended(org, auth)
    # A principal that may not act in the org is refused first, as the gate would, so
    # it records, places and learns nothing: not whether this cell holds the org, nor
    # where it is placed.
    _refuse_another_org(org, auth)
    if (listed := org_registry.listing(org)) is not None:
        await _answer_listed(org, listed, _call.get())
        return
    # An org with a row is judged by its state, held or not: a row that is not active is
    # refused here. A cell's registry holds only the orgs placed on it, so an org with no
    # row is refused below only where this cell would serve, record or place it.
    found = await org_registry.lookup(org)
    if found.suspended or org in _held:
        await _require_admitted(org, found)
        return
    _refuse_remembered(org, found, auth)
    from server.core import pg

    try:
        held = bool(await pg.fetchval(_HOLDS, org))
    except Exception as e:  # re-raised as 503: an unread tenancy refuses, never serves
        raise _unread(org, e) from e
    if held:
        _held.add(org)
        await _require_admitted(org, found)
        return
    if cell.mode() == "recording":
        # A new org past the limit is never recorded: every recorded org can be placed.
        if reason := cell.org_name_refusal(org):
            raise ValidationError(reason)
        await _require_admitted(org, found)
        # A restore to before attach's step 3 whose `loom cell restore` was skipped reads
        # `recording` too: the directory, which says `serving` then, tells the two apart.
        await _require_attaching(org)
        try:
            # Recorded now, or by another process a moment ago (the insert then conflicts).
            if await pg.fetchval_in_transaction(_RECORD, org) or await pg.fetchval(_HOLDS, org):
                _held.add(org)
                return
        except Exception as e:  # re-raised as 503: an unread tenancy refuses, never serves
            raise _unread(org, e) from e
    # Not held, and either `enforced` or the mode moved on since the cached read:
    # placement decides. A configured org a call with no principal acts in (JIT,
    # self-signup) is placed by attach, or by `loom cell update` when it changes: retry.
    if auth is None and org in cell.mine()["configured_orgs"]:
        # No placement of a new org past the limit can succeed: no retry helps.
        if reason := cell.org_name_refusal(org):
            raise ValidationError(reason)
        raise BackendUnavailableError(
            f"org {quoted_name(org)} is configured for this cell and not placed yet (attach "
            "places it, or `loom cell update` once the cell serves)",
            operation="tenancy",
        )
    if not scoped_to(auth, org):
        await _refuse_unscoped(org)
    if found.missing:
        await _refuse_unregistered(org, found)
    winner, deployment_id = await _place_once(org)
    if winner != settings.cell:
        _wrong_cell(org, winner)
    if deployment_id != cell.deployment_id():
        # This cell's name, another deployment's stores: the directory's record of
        # the cell is not this process's. Nothing is written; the operator looks.
        raise BackendUnavailableError(
            f"the router places org {quoted_name(org)} in cell {winner!r} under another deployment "
            "id than this process verified; see loom doctor",
            operation="placement",
        )
    try:
        await pg.execute_in_transaction(TENANCY_ADD, org)
    except TenancyRefusedError:
        raise  # the `loom.tenancy` guard: this process's sessions lost the marker; no retry
    except Exception as e:  # re-raised as 503: the placement stands; the row lands on retry
        log.warning("tenancy: %s placed here, row unconfirmed: %s", log_value(org), log_value(e))
        raise BackendUnavailableError(
            f"org {quoted_name(org)} is placed in this cell but its row is not confirmed "
            f"written yet: {caller_text(e)}",
            operation="tenancy",
        ) from e
    _held.add(org)


async def _answer_listed(org: str, listed: org_move.Listing, call: str) -> None:
    """Answer a call in an org a move lists, by its row's state: 409 `WRONG_CELL` naming the
    peer once `moved` or while `incoming`; 503 `ORG_MOVING` while `sealed`, for a `batch`
    call while `draining`, and for any call but a read or a revocation while `moving`;
    otherwise the org is served, judged by the registry as a held org is."""
    if listed.state in ("moved", "incoming"):
        raise WrongCellError(org, cell=listed.peer_cell, host=listed.peer_host, reason=listed.state)
    if (
        listed.state not in _SERVED
        or (listed.state == "draining" and call == "batch")
        or (listed.state == "moving" and call not in ("read", "narrows"))
    ):
        raise OrgMovingError(org, listed.state)
    await _require_admitted(org, await org_registry.lookup(org))


def _refuse_remembered(
    org: str, found: org_registry.RegistryAnswer, auth: AuthorizationClaims | None
) -> None:
    """Refuse with no read what this process learnt lately: an org placed on another cell
    (409), or a token's own org an early read found with no row (404)."""
    winner = _elsewhere.get(org)
    if winner is not None:
        raise WrongCellError(org, cell=winner)
    if found.missing and scoped_to(auth, org) and _read_lately(_absent, org):
        raise OrgNotFoundError(org)


async def _refuse_suspended(org: str, auth: AuthorizationClaims | None) -> None:
    """With no router: refuse an org the deployment's own directory does not hold active,
    a principal of another org first, so it learns nothing of the org's state."""
    if not org_registry.gates_locally():
        return
    found = await org_registry.lookup(org)
    if found.suspended:
        _refuse_another_org(org, auth)
        raise OrgSuspendedError(org, str(found.state))


def _refuse_another_org(org: str, auth: AuthorizationClaims | None) -> None:
    from server.auth.authz import another_org_refusal, may_act_in_org

    if auth is not None and not may_act_in_org(auth, org):
        raise PermissionError(another_org_refusal(auth, org))


async def _require_admitted(org: str, found: org_registry.RegistryAnswer) -> None:
    """Refuse an org the registry does not admit: 403 for a row that is not active, 404 for
    no row in the required registry, after one early read (cells.md, "An org with no
    row"); 503 when that read fails."""
    if found.missing and org_registry.holds() and not _read_lately(_absent, org):
        if not await cell.read_again():
            raise BackendUnavailableError(
                f"this cell could not read its org registry for org {quoted_name(org)}",
                operation="org_registry",
            )
        found = await org_registry.lookup(org)
        if found.missing:
            _note_read(_absent, org)
    if found.suspended:
        raise OrgSuspendedError(org, str(found.state))
    if found.missing:
        raise OrgNotFoundError(org)


async def _refuse_unregistered(org: str, found: org_registry.RegistryAnswer) -> None:
    """For a token's own org with no row in the required registry: 409 for an org placed
    on another cell, else `_require_admitted`. It reads the placement, which places
    nothing, as the placement call would place the org."""
    placed = await _shared(_placement_reads, org, _read_placement)
    if placed is not None and placed != settings.cell:
        _wrong_cell(org, placed)
    await _require_admitted(org, found)


async def placed_elsewhere(org: str) -> bool:
    """Whether the router places `org` in another cell; the read places nothing. Another
    cell's placement is read once a LOOM_TENANCY_MODE_CACHE_S window, since a move can
    change it; an org on no cell, or on this one, is read again at each call, since it can
    be placed, or held here, at any time.
    False off a cell, for an org this cell holds, and for one no other cell holds."""
    if not settings.cell or await is_held(org):
        return False
    if org not in _elsewhere:
        placed = await _shared(_placement_reads, org, _read_placement)
        if placed is None or placed == settings.cell:
            return False
        _elsewhere.put(org, placed)
    return True


def _wrong_cell(org: str, winner: str) -> NoReturn:
    """Remember that the router placed `org` in cell `winner`, and refuse (409)."""
    _elsewhere.put(org, winner)
    raise WrongCellError(org, cell=winner)


# Why a first cell's directory answer records no new org, by `directory_answer`.
_ANSWERED = {
    cell_router.SERVING: "serving now",
    cell_router.OTHER: "in another state",
    cell_router.UNKNOWN: "unreadable",
}


async def records_new_orgs() -> bool:
    """Whether `ensure_held` records a new org here: the cell is in `recording` and its
    directory answers that it is `attaching`."""
    return cell.mode() == "recording" and not await _why_not_attaching()


async def _why_not_attaching() -> str:
    """Why the directory does not answer that this cell is `attaching`, or ""."""
    answer = await cell_router.directory_answer()
    if answer == cell_router.ATTACHING:
        return ""
    missing = cell_router.unset()
    return f"{', '.join(missing)} unset" if missing else _ANSWERED[answer]


async def _require_attaching(org: str) -> None:
    """Refuse (503) a new org's recording unless the directory answers `attaching`."""
    if why := await _why_not_attaching():
        raise BackendUnavailableError(
            f"org {quoted_name(org)} is new to this cell, which records new orgs only while the "
            f"directory answers that it is attaching ({why})",
            operation="tenancy",
        )


async def _refuse_unscoped(org: str) -> None:
    """Refuse an unheld org for a principal that places none: 409 `WRONG_CELL`, or 503 on a
    first cell whose directory answers `attaching` or cannot be read before it has read
    `serving`, since the org's data may be in this cell until attach places it."""
    if cell.is_first():
        missing = cell_router.unset()
        if missing and not cell_router.has_reader():
            # No background reader and a router setting unset (a CLI past `recording` holds
            # no token, `_ch.check_orgs`): nothing to ask, so the org alone is named.
            raise BackendUnavailableError(
                f"org {quoted_name(org)} is not held by this cell", operation="tenancy"
            )
        answer = await cell_router.directory_answer()
        if answer == cell_router.ATTACHING:
            raise BackendUnavailableError(
                f"org {quoted_name(org)} is not held by this cell yet: attach in progress, which "
                "may still place it here",
                operation="tenancy",
            )
        if answer == cell_router.UNKNOWN:
            why = f"{', '.join(missing)} unset" if missing else "the directory is unreadable"
            raise BackendUnavailableError(
                f"org {quoted_name(org)} is not held by this cell, and {why}", operation="tenancy"
            )
    raise WrongCellError(org)


def _unread(org: str, e: Exception) -> BackendUnavailableError:
    log.warning("tenancy: %s unread: %s", log_value(org), log_value(e))
    return BackendUnavailableError(
        f"this cell cannot tell whether it holds org {quoted_name(org)}: {caller_text(e)}",
        operation="tenancy",
    )


async def _place_once(org: str) -> tuple[str, str]:
    return await _shared(_placing, org, _place)


async def _shared[T](
    calls: dict[str, asyncio.Task[T]], org: str, call: Callable[[str], Coroutine[Any, Any, T]]
) -> T:
    """`call(org)`, shared by the requests of this process waiting on the same org; one
    request cancelled leaves the call running for the others."""
    task = calls.get(org)
    if task is None:
        from server.core.background import create_deferred_task

        task = create_deferred_task(call(org), name="tenancy-router-call")
        calls[org] = task
        task.add_done_callback(functools.partial(_done, calls, org))
    return await asyncio.shield(task)


def _done(calls: dict[str, asyncio.Task[Any]], org: str, task: asyncio.Task[Any]) -> None:
    calls.pop(org, None)
    if not task.cancelled():
        task.exception()  # retrieved: every waiter may have gone


async def _place(org: str) -> tuple[str, str]:
    """Ask the router to place `org` in this cell; the (cell, deployment id) that holds
    it. The router inserts the placement if absent and reads the winner back, so a
    retry is safe."""
    body = {"org": org, "cell": settings.cell, "fingerprint": cell.as_value(cell.mine())}
    answer = await ask_router(org, "placement", "POST", "/cells/v1/placements", json=body)
    winner, deployment_id = answer.get("cell"), answer.get("deployment_id")
    if not isinstance(winner, str) or not winner or not isinstance(deployment_id, str):
        raise BackendUnavailableError(
            f"the router's placement answer for org {quoted_name(org)} names no cell",
            operation="placement",
        )
    return winner, deployment_id


async def _read_placement(org: str) -> str | None:
    """The cell the router's directory places `org` in, or None; it places nothing."""
    path = f"/cells/v1/cells/{settings.cell}/placement"
    answer = await ask_router(org, "placement read", "GET", path, params={"org": org})
    found = answer.get("cell")
    if found is not None and (not isinstance(found, str) or not found):
        raise BackendUnavailableError(
            f"the router's placement read for org {quoted_name(org)} names no cell",
            operation="placement",
        )
    return found


def router_client() -> httpx.AsyncClient:
    """A client for many router calls in a row (`ask_router`'s `client`), which keeps its
    connection between them; the caller closes it."""
    from server.clients._http import new_client

    return new_client(timeout=float(settings.cell_router_timeout_s))


async def ask_router(
    org: str,
    what: str,
    method: str,
    path: str,
    *,
    client: httpx.AsyncClient | None = None,
    quiet: bool = False,
    **httpx_kwargs: Any,
) -> dict[str, Any]:
    """The router's JSON object for one call about `org` with this cell's credential,
    through `client` (`router_client`) or a client of its own. Raise the caller's error for
    a refusal no resend changes (`_raise_router_refusal`), and `BackendUnavailableError`
    (503) when the router is unset, does not answer, refuses otherwise (carrying its
    Retry-After; a router of an earlier build answers an org route 404 with no code) or
    answers no JSON object. `quiet`: log none of these, for a caller that logs its own
    failures."""
    if missing := cell_router.unset():
        raise BackendUnavailableError(
            f"this cell has no router for the {what} of org {quoted_name(org)} "
            f"({', '.join(missing)} unset)",
            operation="placement",
        )
    import httpx

    def warn(message: str, *args: object) -> None:
        if not quiet:
            log.warning(message, *args)

    limit = float(settings.cell_router_timeout_s)
    try:
        # The whole call, not each read: a router trickling its answer is cut off too.
        async with asyncio.timeout(limit), _client(client, limit) as c:
            r = await c.request(
                method,
                f"{cell_router.router_url()}{path}",
                headers={"Authorization": f"Bearer {settings.cell_router_token}"},
                **httpx_kwargs,
            )
    except (httpx.HTTPError, httpx.InvalidURL, TimeoutError) as e:
        warn("%s of %s: router unreachable: %s", what, log_value(org), log_value(e))
        raise BackendUnavailableError(
            f"the router did not answer the {what} of org {quoted_name(org)}", operation="placement"
        ) from e
    try:
        answer = r.json()
    except ValueError:
        answer = None
    if r.status_code != 200 and isinstance(answer, dict):
        _raise_router_refusal(org, r.status_code, answer, r.headers.get("retry-after"))
    if r.status_code != 200:
        warn("%s of %s: router answered %s", what, log_value(org), r.status_code)
        raise BackendUnavailableError(
            f"the router refused the {what} of org {quoted_name(org)} ({r.status_code})",
            operation="placement",
            retry_after_s=_retry_after(r.headers.get("retry-after")),
        )
    if not isinstance(answer, dict):
        warn("%s of %s: router answered no JSON object", what, log_value(org))
        raise BackendUnavailableError(
            f"the router's {what} answer for org {quoted_name(org)} is not a JSON object",
            operation="placement",
        )
    return answer


def _client(
    client: httpx.AsyncClient | None, limit: float
) -> contextlib.AbstractAsyncContextManager[httpx.AsyncClient]:
    """`client` as a context that leaves it open, else a new client closed after."""
    from server.clients._http import new_client

    return contextlib.nullcontext(client) if client is not None else new_client(timeout=limit)


class IdentityIndexOff(BackendUnavailableError):
    """The router keeps no email-to-org index: it holds no lookup key
    (LOOM_ROUTER_IDENTITY_LOOKUP_KEYS)."""


def _raise_router_refusal(
    org: str, status: int, answer: dict[str, Any], retry_after: str | None
) -> None:
    """Raise the caller's error for a router refusal a resend does not change, matched by
    its code: a new org past the length limit or outside the name rule, a name the org
    directory holds or retired, an org.delete of an org not suspended or in its grace, a
    full cell, a stale version, an org the directory has no row or placement for, a spent
    owner claim, a mail domain another org verified, a cell still reading its feed or an
    org whose move is flipping (each retried after its Retry-After), and a router that
    keeps no email-to-org index."""
    code, reason = answer.get("code"), str(answer.get("error", ""))
    if status == 400 and code in ("ORG_TOO_LONG", "VALIDATION_FAILED"):
        raise ValidationError(reason)
    if status == 409 and code == "ORG_EXISTS":
        raise OrgExistsError(reason, org)
    if status == 409 and code == "ORG_NAME_RETIRED":
        raise OrgNameRetiredError(org)
    if status == 409 and code == "ORG_NOT_SUSPENDED":
        raise OrgNotSuspendedError(reason, org)
    if status == 409 and code == "ORG_DELETE_GRACE":
        raise OrgDeleteGraceError(reason, org, str(answer.get("deletable_at", "")))
    if status == 409 and code == "CELL_FULL":
        raise CellFullError(reason)
    if status == 409 and code == "PRECONDITION_FAILED":
        raise PreconditionFailedError(reason, reason=str(answer.get("reason") or "version"))
    if status == 409 and code == "OWNER_CLAIM_SPENT":
        raise OwnerClaimSpentError(reason)
    if status == 409 and code == "DOMAIN_CLAIMED":
        raise DomainClaimedError(reason)
    if status == 409 and code == "DIRECTORY_RECONCILING":
        raise DirectoryReconcilingError(reason, retry_after_s=_retry_after(retry_after))
    if status == 503 and code == "ORG_MOVING":
        raise OrgMovingError(
            org, str(answer.get("state") or "flipping"), retry_after_s=_retry_after(retry_after)
        )
    if (status, code) in ((404, "ORG_NOT_FOUND"), (409, "ORG_NOT_PLACED")):
        raise NotFoundError(reason)
    if status == 503 and code == "IDENTITY_INDEX_OFF":
        raise IdentityIndexOff(reason, operation="placement")


def _retry_after(value: str | None) -> int:
    """The router's Retry-After in whole seconds, 1 to 60 (its rate's window); 1 when
    it sends none or one this cell cannot read."""
    try:
        return min(max(int(value or 1), 1), 60)
    except ValueError:
        return 1

"""The tenancy check: a cell serves only the orgs it holds (docs/architecture/cells.md,
"The tenancy check and placement").

The transports call `acted_for_and_held` for the org a verified call acts in, before
anything is written: it checks the subject the token acts for (`authz.check_acted_for`) on
every deployment, then the cell (`ensure_held`, which passes every org with `LOOM_CELL`
unset). Only callers with no verified principal (the sign-ups, the agent claim, JIT
sign-in, the CLI) call `ensure_held` alone, and `authz._check_restricted`, which runs after
the gate's acted-for check. With `LOOM_CELL` set, `ensure_held` decides:

- a principal that may not act in the org (a token of another org) is refused first,
  as the gate would refuse it, so it records, places and learns nothing;
- an org the cell holds (a `loom.tenancy` row, or one this process has already seen
  held: a held org is never wrong to serve) passes with no further read;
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
import functools
import logging
import time
from typing import TYPE_CHECKING

from server.core import cell, cell_router
from server.core.cell import ORG_FREE
from server.core.errors import (
    BackendUnavailableError,
    TenancyRefusedError,
    ValidationError,
    WrongCellError,
    caller_text,
)
from server.core.logging_config import log_value
from server.settings import settings

if TYPE_CHECKING:
    from server.auth.jwt import AuthorizationClaims

log = logging.getLogger(__name__)


# Orgs this process has seen held. Only grows: a tenancy row is never deleted.
_held: set[str] = set()
# Orgs the router answered are placed in another cell, and where: a placement never
# changes, so a client calling the wrong cell costs no router call after the first.
# Bounded: past the bound the oldest is forgotten and asked for again.
_ORG_CACHE_MAX = 10_000  # not a setting: a memory bound on each per-org cache here
_elsewhere: dict[str, str] = {}
# Orgs `is_held` read as not held, and when (monotonic): read again after
# LOOM_TENANCY_MODE_CACHE_S, so a caller acting in another org reads it once a window.
_not_held: dict[str, float] = {}
# The placement running in this process for each org: requests arriving together for a
# new org share one router call.
_placing: dict[str, asyncio.Task[tuple[str, str]]] = {}

_HOLDS = "SELECT 1 FROM loom.tenancy WHERE org = $1"
# Records the org only while the mode is `recording`; the mode row is read FOR SHARE, so
# attach's write of `enforced` waits for a running insert and a later insert reads it.
_RECORD = (
    "INSERT INTO loom.tenancy (org) SELECT $1::text FROM loom.tenancy_mode "
    "WHERE mode = 'recording' FOR SHARE ON CONFLICT (org) DO NOTHING RETURNING 1"
)
_ADD = "INSERT INTO loom.tenancy (org) VALUES ($1) ON CONFLICT (org) DO NOTHING"


def attributable(org: str) -> bool:
    """Whether a request's telemetry may name `org`: always outside a cell; in one,
    only an org this process has seen held, so a call refused for another cell's org,
    or before its org was checked, leaves no row keyed by that org here."""
    return not settings.cell or org in ORG_FREE or org in _held


async def is_held(org: str, *, unread_raises: bool = False) -> bool:
    """Whether this cell holds `org`, read from its row on a cache miss, placing and
    recording nothing; an unread row counts as not held (with `unread_raises`, raises the
    cell check's 503), and a not-held answer may be up to LOOM_TENANCY_MODE_CACHE_S old.
    An org known placed elsewhere is not held, with no read: a placement never changes."""
    if not settings.cell or org in ORG_FREE or org in _held:
        return True
    if org in _elsewhere:
        return False
    read_at = _not_held.get(org)
    if read_at is not None and time.monotonic() - read_at < settings.tenancy_mode_cache_s:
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
        _not_held.pop(org, None)
    else:
        _not_held.pop(org, None)  # re-read: it goes to the back, by its last read
        if len(_not_held) >= _ORG_CACHE_MAX:
            _not_held.pop(next(iter(_not_held)))
        _not_held[org] = time.monotonic()
    return held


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
    recorded or refused, never placed."""
    from server.auth.authz import check_acted_for

    await check_acted_for(auth, org)
    await ensure_held(org, auth if principal else None)


def refused_because(e: PermissionError, auth: AuthorizationClaims | None) -> str:
    """Why `acted_for_and_held` refused `auth`, for the caller, read from the refusal's
    kind rather than its text."""
    from server.auth.authz import ActedForRefused, with_unwielded_note

    if isinstance(e, ActedForRefused):
        return "the subject this token acts for is refused there"
    return with_unwielded_note("the token is for another org", auth)


async def ensure_held(org: str | None, auth: AuthorizationClaims | None) -> None:
    """Pass when this cell holds `org`, recording or placing it as the mode allows.
    Raise `PermissionError` (403) first for a principal that may not act in the org,
    `WrongCellError` (409) for another cell's org, `ValidationError` (422) for a new org
    longer than `cell.ORG_MAX_BYTES`, `BackendUnavailableError` (503) when the cell
    cannot tell, `TenancyRefusedError` (503, not retried) when the `loom.tenancy` guard
    refuses its row because this process's sessions lost the marker. Nothing is written for
    an org refused."""
    if not settings.cell or org is None or org in ORG_FREE:
        return
    # A principal that may not act in the org is refused first, as the gate would, so
    # it records, places and learns nothing: not whether this cell holds the org, nor
    # where it is placed.
    from server.auth.authz import may_act_in_org

    if auth is not None and not may_act_in_org(auth, org):
        raise PermissionError("token is for another org")
    if org in _held:
        return
    if org in _elsewhere:
        raise WrongCellError(org, cell=_elsewhere[org])
    from server.core import pg

    try:
        held = bool(await pg.fetchval(_HOLDS, org))
    except Exception as e:  # re-raised as 503: an unread tenancy refuses, never serves
        raise _unread(org, e) from e
    if held:
        _held.add(org)
        return
    if cell.mode() == "recording":
        # A new org past the limit is never recorded: every recorded org can be placed.
        if reason := cell.org_name_refusal(org):
            raise ValidationError(reason)
        # A restore to before attach's step 3 whose `loom cell restore` was skipped reads
        # `recording` too: the directory, which says `serving` then, tells the two apart.
        await _require_attaching(org)
        try:
            # Recorded now, or by another process a moment ago (the insert then conflicts).
            if await pg.fetchval(_RECORD, org) or await pg.fetchval(_HOLDS, org):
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
            f"org {org!r} is configured for this cell and not placed yet (attach places it, "
            "or `loom cell update` once the cell serves)",
            operation="tenancy",
        )
    if not scoped_to(auth, org):
        await _refuse_unscoped(org)
    winner, deployment_id = await _place_once(org)
    if winner != settings.cell:
        if len(_elsewhere) >= _ORG_CACHE_MAX:
            _elsewhere.pop(next(iter(_elsewhere)))
        _elsewhere[org] = winner
        raise WrongCellError(org, cell=winner)
    if deployment_id != cell.deployment_id():
        # This cell's name, another deployment's stores: the directory's record of
        # the cell is not this process's. Nothing is written; the operator looks.
        raise BackendUnavailableError(
            f"the router places org {org!r} in cell {winner!r} under another deployment "
            "id than this process verified; see loom doctor",
            operation="placement",
        )
    try:
        await pg.execute(_ADD, org)
    except TenancyRefusedError:
        raise  # the `loom.tenancy` guard: this process's sessions lost the marker; no retry
    except Exception as e:  # re-raised as 503: the placement stands; the row lands on retry
        log.warning("tenancy: %s placed here, row unwritten: %s", log_value(org), log_value(e))
        raise BackendUnavailableError(
            f"org {org!r} is placed in this cell but its row is not written yet: {caller_text(e)}",
            operation="tenancy",
        ) from e
    _held.add(org)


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
            f"org {org!r} is new to this cell, which records new orgs only while the "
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
                f"org {org!r} is not held by this cell", operation="tenancy"
            )
        answer = await cell_router.directory_answer()
        if answer == cell_router.ATTACHING:
            raise BackendUnavailableError(
                f"org {org!r} is not held by this cell yet: attach in progress, which may "
                "still place it here",
                operation="tenancy",
            )
        if answer == cell_router.UNKNOWN:
            why = f"{', '.join(missing)} unset" if missing else "the directory is unreadable"
            raise BackendUnavailableError(
                f"org {org!r} is not held by this cell, and {why}", operation="tenancy"
            )
    raise WrongCellError(org)


def _unread(org: str, e: Exception) -> BackendUnavailableError:
    log.warning("tenancy: %s unread: %s", log_value(org), log_value(e))
    return BackendUnavailableError(
        f"this cell cannot tell whether it holds org {org!r}: {caller_text(e)}",
        operation="tenancy",
    )


async def _place_once(org: str) -> tuple[str, str]:
    """`_place`, shared by the requests of this process waiting on the same org; one
    request cancelled leaves the call running for the others."""
    task = _placing.get(org)
    if task is None:
        from server.core.background import create_deferred_task

        task = create_deferred_task(_place(org), name="tenancy-placement")
        _placing[org] = task
        task.add_done_callback(functools.partial(_placed, org))
    return await asyncio.shield(task)


def _placed(org: str, task: asyncio.Task[tuple[str, str]]) -> None:
    _placing.pop(org, None)
    if not task.cancelled():
        task.exception()  # retrieved: every waiter may have gone


async def _place(org: str) -> tuple[str, str]:
    """Ask the router to place `org` in this cell; the (cell, deployment id) that holds
    it. The router inserts the placement if absent and reads the winner back, so a
    retry is safe."""
    url = cell_router.router_url()
    if missing := cell_router.unset():
        raise BackendUnavailableError(
            f"this cell has no router to place a new org with ({', '.join(missing)} unset)",
            operation="placement",
        )
    import httpx

    body = {"org": org, "cell": settings.cell, "fingerprint": cell.as_value(cell.mine())}
    limit = float(settings.cell_router_timeout_s)
    try:
        # The whole call, not each read: a router trickling its answer is cut off too.
        async with asyncio.timeout(limit), httpx.AsyncClient(timeout=limit) as c:
            r = await c.post(
                f"{url}/cells/v1/placements",
                json=body,
                headers={"Authorization": f"Bearer {settings.cell_router_token}"},
            )
    except (httpx.HTTPError, httpx.InvalidURL, TimeoutError) as e:
        log.warning("placement of %s: router unreachable: %s", log_value(org), log_value(e))
        raise BackendUnavailableError(
            f"the router did not answer the placement of org {org!r}", operation="placement"
        ) from e
    try:
        answer = r.json()
    except ValueError:
        answer = None
    if r.status_code == 400 and isinstance(answer, dict) and answer.get("code") == "ORG_TOO_LONG":
        # A new org name past the router's limit: the caller's to fix, never retried.
        raise ValidationError(str(answer.get("error", "")))
    if r.status_code != 200:
        log.warning("placement of %s: router answered %s", log_value(org), r.status_code)
        raise BackendUnavailableError(
            f"the router refused the placement of org {org!r} ({r.status_code})",
            operation="placement",
            retry_after_s=_retry_after(r.headers.get("retry-after")),
        )
    unnamed = BackendUnavailableError(
        f"the router's placement answer for org {org!r} names no cell", operation="placement"
    )
    if not isinstance(answer, dict):
        raise unnamed
    winner, deployment_id = answer.get("cell"), answer.get("deployment_id")
    if not isinstance(winner, str) or not winner or not isinstance(deployment_id, str):
        raise unnamed
    return winner, deployment_id


def _retry_after(value: str | None) -> int:
    """The router's Retry-After in whole seconds, 1 to 60 (its rate's window); 1 when
    it sends none or one this cell cannot read."""
    try:
        return min(max(int(value or 1), 1), 60)
    except ValueError:
        return 1

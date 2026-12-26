"""The mark of a deleted memory whose whole text the refusal policy holds as a deleted
value, so a restore of it is refused, on a `memory.list` page of deleted rows, for a
caller who holds the role `memory.restore` needs on the namespace."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Sequence
from typing import Final, Protocol

from server.auth import authz
from server.core import pg
from server.core.ch import NoRoom, get_client, pool_has_room, stops_when_cut
from server.identity.domain.read_scope import honours_read_scope
from server.memory.store import refusals as refusal_store
from server.memory.store.rows import MemoryRow
from server.observability import degradations
from server.observability.budget_shape import note_costlier_budget_shape
from server.operations.base import Role

log = logging.getLogger(__name__)

RESTORE = "memory.restore"
# not a setting: the seconds the role read and the policy lookup may add to a page,
# priced in the shape below
PROBE_WITHIN_S = 0.2
# the shape of a list that read the caller's role and the policy for its marks
SHAPE: Final = "restore_marks"
# What `degraded` names when the deleted rows of a page were not looked up
UNREAD: Final = "restore_refusals_unread"


class _Listed(Protocol):
    restore_refused: bool


class _RoleUnverified(Exception):
    """The caller's role on the namespace could not be verified, so no row was looked up."""


async def mark_restore_refused(
    org: str,
    namespace: str,
    pairs: Sequence[tuple[_Listed, MemoryRow]],
    *,
    narrowed: bool,
    within_s: float = PROBE_WITHIN_S,
    by: float | None = None,
) -> None:
    """Set `restore_refused` on each deleted entry of a page whose whole text the
    refusal policy of its user holds as a deleted value: the row a deletion removed,
    and any other deleted row of that user with the same text. It is an exact lookup of
    the fingerprint a deletion records a whole value under, one for the page
    (`refusal_store.refused_whole_texts`). A row that respells a deleted text or holds
    it inside other text, and a row whose value is not text, get no mark:
    `memory.restore` decides for them, and an entry without the mark says nothing.

    Only a caller who holds the role `memory.restore` needs on the namespace gets the
    mark, in a request that reads the whole namespace: `narrowed` says the request is
    bound below it (a token pinned to a user or a session, a request's `read_scope`, a
    narrowed audience), which the gate refuses the op to, and such a request reads
    neither the role nor the policy. The namespace's policy rules and its review rule,
    which the gate also asks, are not read: a caller whom one of them denies the op
    still gets the mark, of text the list serves it.

    The marks never fail the list. Only the rows of the namespace asked for are looked
    up. The role and the policy are read only with a free pool slot of the store that
    holds them, and the request's shape is then noted as `SHAPE`, after the page's link
    read and unless a costlier shape is noted. The role read, the hashes and the lookup
    take at most `within_s` together, and no longer than until the loop time `by` when
    one is given; the ClickHouse statements are ones it stops when they are cut, and
    under Postgres a cut statement's connection is given back within the pool's release
    bound. When the role or the policy cannot be read, or not in that time, no row is
    marked and `degraded` says why."""
    held = [
        (entry, row)
        for entry, row in pairs
        if row.namespace == namespace and _whole_deleted_text(row)
    ]
    if not held or (narrowed and not honours_read_scope(RESTORE)):
        return
    if by is not None:
        within_s = min(within_s, max(0.0, by - asyncio.get_running_loop().time()))
    try:
        await _marked(org, namespace, held, within_s)
    except Exception as e:  # noqa: BLE001 — a mark is left out, the list answers
        why = _why(e)
        log.warning("memory.list: the restore marks were not read: %s", why)
        degradations.partial("memory.list", UNREAD, why)


async def _marked(
    org: str, namespace: str, held: Sequence[tuple[_Listed, MemoryRow]], within_s: float
) -> None:
    """Mark the entries of `held` whose whole text the policy holds, for a caller who
    holds the role `memory.restore` needs. Raises what a read raises, `NoRoom` under a
    full pool, `TimeoutError` past `within_s` (before any read when none of it is left)
    and `_RoleUnverified` for a role that could not be verified, with no entry marked."""
    role = _restore_role()  # before the clock starts: no read, and a first call's import
    if within_s <= 0:  # a read started now would be cut at its first wait
        raise TimeoutError
    # Optional work beside the page: a statement that waits for a slot stands in the
    # queue ahead of the reads sent after it. The grants and the policy are read in the
    # same store, ClickHouse or Postgres.
    if not (pg.pool_has_room(1) if pg.enabled() else pool_has_room(1)):
        raise NoRoom("no free pool slot")
    note_costlier_budget_shape("memory.list", SHAPE)
    with stops_when_cut():
        async with asyncio.timeout(within_s):
            may = await authz.row_reach(org, namespace, role)
            if may is None:
                raise _RoleUnverified
            if not may:
                return
            texts = [(row.user_id or "-", row.value) for _entry, row in held]
            refused = await refusal_store.refused_whole_texts(get_client(), org, namespace, texts)
    for (entry, _row), hit in zip(held, refused, strict=True):
        entry.restore_refused = hit


def _why(e: Exception) -> str:
    """What `degraded` says of a page whose marks were left out: the bound that was
    met, the role that could not be verified, else the error's class."""
    if isinstance(e, NoRoom):
        return "pool"
    if isinstance(e, TimeoutError):
        return "time bound"
    if isinstance(e, _RoleUnverified):
        return "role not verified"
    return type(e).__name__


def _whole_deleted_text(row: MemoryRow) -> bool:
    """Whether the page read the whole text of a deleted `row` and may say something of
    it: a deleted row, not redacted since and not graded `high`, whose value is text
    that the stored preview holds whole. A preview cut at the stored length is not the
    text a deletion recorded. A value that is not text is not looked up, and
    `memory.restore` answers for it. A `high` row's value is read by key only, through
    an audited read, and the list sends nothing derived from it."""
    return (
        row.tombstoned_at is not None
        and row.redacted_at is None
        and row.sensitivity != "high"
        and not row.value_truncated
        and isinstance(row.value, str)
        and row.value != ""
    )


def _restore_role() -> Role:
    """The role `memory.restore` needs on a namespace, as its declaration says."""
    from server.operations.registry import OPERATIONS_BY_NAME

    return OPERATIONS_BY_NAME[RESTORE].required_role

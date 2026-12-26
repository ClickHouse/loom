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

log = logging.getLogger(__name__)

RESTORE = "memory.restore"
# not a setting: the seconds the policy lookup may add to a page, priced in the shape below
PROBE_WITHIN_S = 0.2
# the shape of a list that read the policy for its marks
SHAPE: Final = "restore_marks"
# What `degraded` names when the deleted rows of a page were not looked up
UNREAD: Final = "restore_refusals_unread"


class _Listed(Protocol):
    restore_refused: bool


async def mark_restore_refused(
    org: str,
    namespace: str,
    pairs: Sequence[tuple[_Listed, MemoryRow]],
    *,
    narrowed: bool,
    within_s: float = PROBE_WITHIN_S,
) -> None:
    """Set `restore_refused` on each deleted entry of a page whose whole text the
    refusal policy of its user holds as a deleted value: the row a deletion removed,
    and any other deleted row of that user with the same text. It is an exact lookup of
    the fingerprint a deletion records a whole value under, one for the page
    (`refusal_store.refused_whole_texts`). A row that respells a deleted text or holds
    it inside other text, and a row whose value is not text, get no mark:
    `memory.restore` decides for them, and an entry without the mark says nothing.
    `narrowed` says the request reads below the whole namespace. A page with a row to
    look up, for a caller who gets the mark, notes the request's shape as `SHAPE`,
    after the page's link read and unless a costlier shape is noted.

    The marks never fail the list. Only the rows of the namespace asked for are looked
    up. Under ClickHouse the policy is read only with a free pool slot. The hashes and
    the lookup take at most `within_s`, and the lookup is a statement ClickHouse stops
    when it is cut. When the role or the policy cannot be read, or not in that time, no
    row is marked and `degraded` says why."""
    held = [
        (entry, row)
        for entry, row in pairs
        if row.namespace == namespace and _whole_deleted_text(row)
    ]
    if not held:
        return
    try:
        unread = await _marked(org, namespace, held, narrowed, within_s)
    except Exception as e:  # noqa: BLE001 — a mark is left out, the list answers
        log.warning("memory.list: the restore marks were not read: %s", type(e).__name__)
        degradations.partial("memory.list", UNREAD, _why(e))
        return
    if unread:
        degradations.partial("memory.list", UNREAD, unread)


async def _marked(
    org: str,
    namespace: str,
    held: Sequence[tuple[_Listed, MemoryRow]],
    narrowed: bool,
    within_s: float,
) -> str:
    """Mark the entries of `held` whose whole text the policy holds, for a caller who
    gets the mark. Why no row was looked up for a caller whose role could not be
    verified, else ''. Raises what a read raises, `NoRoom` under a full ClickHouse pool
    and `TimeoutError` past `within_s`, with no entry marked."""
    may = await _may_restore(org, namespace, narrowed)
    if not may:
        return "" if may is False else "role not verified"
    note_costlier_budget_shape("memory.list", SHAPE)
    # Optional work beside the page: a statement that waits for a slot stands in the
    # queue ahead of the reads sent after it. The Postgres policy takes no slot.
    if not pg.enabled() and not pool_has_room(1):
        raise NoRoom("no free ClickHouse pool slot")
    texts = [((org, namespace, row.user_id or "-"), row.value) for _entry, row in held]
    with stops_when_cut():
        async with asyncio.timeout(within_s):
            refused = await refusal_store.refused_whole_texts(get_client(), texts)
    for (entry, _row), hit in zip(held, refused, strict=True):
        entry.restore_refused = hit
    return ""


def _why(e: Exception) -> str:
    """What `degraded` says of a page whose marks an error left out: the bound that
    was met, else the error's class."""
    if isinstance(e, NoRoom):
        return "pool"
    if isinstance(e, TimeoutError):
        return "time bound"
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


async def _may_restore(org: str, namespace: str, narrowed: bool) -> bool | None:
    """Whether the caller holds the role `memory.restore` needs on the namespace, with a
    token not bounded below it: the gate refuses the op to such a token. None for a role
    that could not be verified. The namespace's policy rules, which the gate also asks,
    are not read: a caller whom a rule denies the op still gets the mark, of text the
    list serves it."""
    from server.operations.registry import OPERATIONS_BY_NAME

    if narrowed and not honours_read_scope(RESTORE):
        return False
    role = OPERATIONS_BY_NAME[RESTORE].required_role
    return await authz.row_reach(org, namespace, role)

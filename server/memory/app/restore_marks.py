"""The mark of a deleted memory whose restore the refusal policy would refuse, on a
`memory.list` page of deleted rows, for a caller who holds the role `memory.restore`
needs on the namespace."""

from __future__ import annotations

import asyncio
from collections.abc import Sequence
from itertools import batched
from typing import Final, Protocol

from server.auth import authz
from server.core.ch import get_client
from server.identity.domain.read_scope import honours_read_scope
from server.memory.store import refusals as refusal_store
from server.memory.store.rows import MemoryRow
from server.observability import degradations
from server.observability.budget_shape import note_costlier_budget_shape

RESTORE = "memory.restore"
# not a setting: the seconds the policy read may add to a page, priced in the shape below
PROBE_WITHIN_S = 0.2
# the shape of a list that read the policy for its marks
SHAPE: Final = "restore_marks"
# The rows one digest match takes. The runs of their texts are hashed between two awaits,
# so the batch bounds how long a page holds the event loop and how far it runs past its
# time.
PROBE_ROWS = 50  # not a setting: a bound on the work between two awaits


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
    """Set `restore_refused` on each deleted entry of a page whose text the refusal
    policy of its user matches: the digest match the write fence runs on the row
    `memory.restore` would write, read from the page's stored preview. `narrowed` says
    the request reads below the whole namespace. A page with a row to match, for a
    caller who gets the mark, notes the request's shape as `SHAPE`, after the page's
    link read and unless a costlier shape is noted. The sizes of the page's refusal
    scopes are read once, then the page is matched newest first, a batch at a time,
    within `within_s`. A row past that time, and every row when the policy cannot be
    read, is left unmarked and the answer says so in `degraded`: `memory.restore` is
    the gate, and an entry without the mark says nothing."""
    held = [(entry, row) for entry, row in pairs if _whole_deleted_text(row)]
    if not held or not await _may_restore(org, namespace, narrowed):
        return
    note_costlier_budget_shape("memory.list", SHAPE)
    ch = get_client()
    parts = batched(held, PROBE_ROWS)
    try:
        async with asyncio.timeout(within_s):
            probes = [
                refusal_store.read_probe(
                    (org, namespace, row.user_id or "-"), [row.value], erasure_only=False
                )
                for _entry, row in held
            ]
            async for refused in refusal_store.refused_probes(ch, probes, PROBE_ROWS):
                for (entry, _row), hit in zip(next(parts), refused, strict=True):
                    entry.restore_refused = hit
    except Exception as e:  # noqa: BLE001 — a mark is left out, the list answers
        degradations.partial("memory.list", "restore_refusals_unread", e)


def _whole_deleted_text(row: MemoryRow) -> bool:
    """Whether the page read the whole text a restore of `row` would write and may say
    something of it: a deleted row, not redacted since and not graded `high`, whose
    stored preview is its value. A preview cut at the stored length could match a
    refusal the value does not, or miss one it does. A `high` row's value is read by key
    only, through an audited read, and the list sends nothing derived from it: a mark
    would tell a writer who had a guessed text refused whether the hidden value holds
    it."""
    return (
        row.tombstoned_at is not None
        and row.redacted_at is None
        and row.sensitivity != "high"
        and not row.value_truncated
        and row.value not in (None, "")
    )


async def _may_restore(org: str, namespace: str, narrowed: bool) -> bool:
    """Whether the caller holds the role `memory.restore` needs on the namespace, with a
    token not bounded below it: the gate refuses the op to such a token. A role that
    could not be verified is no role. The namespace's policy rules, which the gate also
    asks, are not read: a caller whom a rule denies the op still gets the mark, of text
    the list serves it."""
    from server.operations.registry import OPERATIONS_BY_NAME

    if narrowed and not honours_read_scope(RESTORE):
        return False
    role = OPERATIONS_BY_NAME[RESTORE].required_role
    return await authz.row_reach(org, namespace, role) is True

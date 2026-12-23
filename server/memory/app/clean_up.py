"""memory.clean_up: the memories of a namespace to consider removing.

`report` answers the groups (`domain.clean_up`) and keeps each of them on its own for ten
minutes, one read at a time per group whoever asks, so a group that is slow or fails costs
the others nothing. The op pages one kept group for one caller: it leaves out the rows
outside the caller's read scope and reads the heads of the page again from the authority,
so a memory that was expired, corrected or verified since is gone from the next answer."""

from __future__ import annotations

import asyncio
import contextvars
import functools
import logging
from collections.abc import Collection, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from itertools import batched
from typing import Final

from server.core.cursors import decode_bound_key, encode_bound_key
from server.core.datetimes import naive_utc_now
from server.core.single_flight import SingleFlight
from server.core.ttl_cache import TtlCache
from server.identity.app.request_scope import request_scope
from server.identity.domain.read_scope import row_in_read_scope
from server.memory.api.models_clean_up import (
    CleanUpGroup,
    CleanUpRow,
    MemoryCleanUpInput,
    MemoryCleanUpOutput,
)
from server.memory.app import past_time
from server.memory.app.served_reads import RECALL_OPS
from server.memory.domain.clean_up import (
    GROUPS,
    WHY_NOT_EXPIRE,
    WINDOW_DAYS,
    Group,
    Report,
    ReportRow,
    position,
    reason_of,
    still_listed,
)
from server.memory.domain.delete_marks import trace_body
from server.memory.store import clean_up as store
from server.memory.store.reads import memory_rows_by_identity_keys
from server.memory.store.rows import MemoryRow
from server.observability import degradations
from server.settings import settings

log = logging.getLogger(__name__)

OP: Final = "memory.clean_up"
KEEP_S: Final = 600.0  # not a setting: the age of a report the op's docs state
KEEP_FAILED_S: Final = 60.0  # not a setting: when a failed group is read again
READ_S: Final = 2.0  # not a setting: the op's latency budget
_KEPT_ROWS: Final = 100_000  # not a setting: about 70 MB of keys, hashes and names


@dataclass(frozen=True, slots=True)
class _Found:
    """One group as `report` keeps it."""

    rows: tuple[ReportRow, ...] = ()
    total: int = 0
    receipts_since: str | None = None
    unread: bool = False


# (org, namespace, group, the seconds each statement had): a group that failed in the op's
# two seconds is still read for a caller that waits longer.
_Key = tuple[str, str, Group, float]
_kept: TtlCache[_Key, _Found] = TtlCache(
    KEEP_S, name="memory.clean_up", weigh=lambda found: len(found.rows) + 1, maxweight=_KEPT_ROWS
)
_reading: SingleFlight[_Key, _Found] = SingleFlight()
_dating: SingleFlight[tuple[str, float], str | None] = SingleFlight()


async def report(
    org: str, namespace: str, groups: Collection[Group], *, limit_s: float = READ_S
) -> Report:
    """The groups named, for the whole namespace: a caller that serves the rows applies its
    reader's scope. `limit_s` bounds each statement."""
    found = dict(
        zip(
            groups,
            await asyncio.gather(*(_group((org, namespace, g, limit_s)) for g in groups)),
            strict=True,
        )
    )
    return Report(
        rows={g: f.rows for g, f in found.items()},
        totals={g: f.total for g, f in found.items()},
        receipts_since=next(
            (f.receipts_since for f in found.values() if f.receipts_since is not None), None
        ),
        unread=tuple(g for g, f in found.items() if f.unread),
    )


async def _group(key: _Key) -> _Found:
    if (hit := _kept.get(key)) is not None:
        return hit
    # Every reader of the namespace shares the answer: no caller's context.
    return await _reading.run(key, functools.partial(_read, key), context=contextvars.Context())


async def _read(key: _Key) -> _Found:
    from server.auth.context import org_quota_key
    from server.core.ch import set_query_tag, set_quota_key

    org, namespace, group, limit_s = key
    set_query_tag(OP)
    set_quota_key(org_quota_key(org))
    try:
        found = await _judge(org, namespace, group, limit_s)
    except Exception as e:  # noqa: BLE001 — a group that fails must not take the others' rows
        log.warning("%s: %s of %s/%s was not read: %s", OP, group, org, namespace, e)
        found = _Found(unread=True)
    _kept.put(key, found, ttl_s=KEEP_FAILED_S if found.unread else KEEP_S)
    return found


async def _judge(org: str, namespace: str, group: Group, limit_s: float) -> _Found:
    if group != "misleading":
        since = await _dating.run((org, limit_s), functools.partial(_short_since, org, limit_s))
        if since is not None:
            return _Found(receipts_since=since)
    rows, total = await store.group_rows(
        org,
        namespace,
        group,
        since=_window_start(),
        operations=RECALL_OPS,
        limit_s=limit_s,
    )
    return _Found(rows=tuple(rows), total=total)


def _window_start() -> datetime:
    return naive_utc_now() - timedelta(days=WINDOW_DAYS)


async def _short_since(org: str, limit_s: float) -> str | None:
    """`Report.receipts_since`: None when the org's reads are kept for the whole window."""
    if not settings.read_receipts_enabled:
        return ""
    since = await store.kept_since(org, limit_s=limit_s)
    if since is None:
        return ""
    return None if since <= _window_start() else since.date().isoformat()


async def _standing(
    org: str, namespace: str, group: Group, rows: Sequence[ReportRow], wanted: int
) -> tuple[list[tuple[ReportRow, MemoryRow]], int]:
    """The first `wanted` of `rows` that the group still lists, each with its head now, and
    how many of those passed on the way it no longer does."""
    standing: list[tuple[ReportRow, MemoryRow]] = []
    left = 0
    for batch in batched(rows, wanted):
        keys = [(org, namespace, r.agent, r.user_id, r.session_id, r.memory_key) for r in batch]
        heads = await memory_rows_by_identity_keys(keys)
        for row, key in zip(batch, keys, strict=True):
            head = heads.get(key)
            if head is None or not still_listed(group, row, head):
                left += 1
            else:
                standing.append((row, head))
                if len(standing) == wanted:
                    return standing, left
    return standing, left


async def handle_memory_clean_up(input: MemoryCleanUpInput) -> MemoryCleanUpOutput:
    org, namespace, group = input.org, input.namespace, input.group
    bound = (OP, org, namespace, str(group))
    after = _decoded(input.cursor, bound) if input.cursor else None
    found, window = await asyncio.gather(
        report(org, namespace, (group,) if group else GROUPS),
        past_time.window_days(org, namespace),
    )
    for unread in found.unread:
        degradations.partial(OP, f"{unread}_unread")
    scope = request_scope()
    rows = {
        g: [r for r in listed if row_in_read_scope(scope, r.user_id, r.session_id)]
        for g, listed in found.rows.items()
    }
    # A total past the rows held counts rows whose user it does not say.
    totals = {g: len(rows[g]) if scope.narrowed else found.totals[g] for g in rows}
    out = MemoryCleanUpOutput(
        may_expire=window is None,
        why_not="" if window is None else WHY_NOT_EXPIRE,
        receipts_since=found.receipts_since,
    )
    if group:
        ahead = [r for r in rows[group] if after is None or position(group, r) > after]
        # One past the page tells whether another follows.
        standing, left = await _standing(org, namespace, group, ahead, input.limit + 1)
        totals[group] -= left
        page = standing[: input.limit]
        out.rows = [_wire(group, row, head) for row, head in page]
        if len(standing) > input.limit:
            out.next_cursor = _encoded(position(group, page[-1][0]), bound)
    out.groups = [CleanUpGroup(group=g, total=total) for g, total in totals.items()]
    return out


def _encoded(at: tuple[int, str], bound: Sequence[str]) -> str:
    return encode_bound_key(bound, f"{at[0]}|{at[1]}")


def _decoded(cursor: str, bound: Sequence[str]) -> tuple[int, str]:
    value, _, memory_id = decode_bound_key(cursor, bound).partition("|")
    return int(value), memory_id


def _wire(group: Group, row: ReportRow, head: MemoryRow) -> CleanUpRow:
    return CleanUpRow(
        memory_key=row.memory_key,
        memory_id=row.memory_id,
        version_text=str(head.version),
        agent=row.agent,
        user_id=row.user_id,
        session_id=row.session_id,
        reason=reason_of(group, row),
        misled=row.misled,
        used=row.used,
        served_days=row.served_days,
        last_served_on=row.last_served_on,
        source_ref=trace_body(head.source_trace),
    )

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
from collections.abc import Callable, Collection, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from itertools import batched
from typing import Final, NamedTuple

from server.core import tenant_pool
from server.core.cursors import decode_bound_key, encode_bound_key
from server.core.datetimes import naive_utc_now
from server.core.errors import BackendUnavailableError
from server.core.ifc import copied_class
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
from server.memory.domain.provenance import fenced_class
from server.memory.domain.worklist import MISLEADING_MEMORY, Caller, Entry
from server.memory.store import clean_up as store
from server.memory.store.reads import memory_rows_by_identity_keys
from server.memory.store.rows import MemoryRow, version_time
from server.observability import degradations
from server.settings import settings

log = logging.getLogger(__name__)

OP: Final = "memory.clean_up"
KEEP_S: Final = 600.0  # not a setting: the age of a report the op's docs state
KEEP_FAILED_S: Final = 60.0  # not a setting: when a failed group is read again
READ_S: Final = 2.0  # not a setting: the op's latency budget
_KEPT_ROWS: Final = 100_000  # not a setting: about 70 MB of keys, hashes and names
_HEADS_A_READ: Final = 100  # not a setting: the fewest heads `standing` reads at once


@dataclass(frozen=True, slots=True)
class _Found:
    """One group as `report` keeps it."""

    rows: tuple[ReportRow, ...] = ()
    total: int = 0
    receipts_since: str | None = None
    unread: bool = False


class _Key(NamedTuple):
    """What `report` keeps a group by: one that failed in the op's two seconds (`limit_s`) is
    still read for a caller that waits longer."""

    org: str
    namespace: str
    group: Group
    limit_s: float
    only_takeable: bool


_kept: TtlCache[_Key, _Found] = TtlCache(
    KEEP_S, name="memory.clean_up", weigh=lambda found: len(found.rows) + 1, maxweight=_KEPT_ROWS
)
_reading: SingleFlight[_Key, _Found] = SingleFlight()
_dating: SingleFlight[tuple[str, float], str | None] = SingleFlight()


async def report(
    org: str,
    namespace: str,
    groups: Collection[Group],
    *,
    limit_s: float = READ_S,
    only_takeable: bool = False,
) -> Report:
    """The groups named, for the whole namespace: a caller that serves the rows applies its
    reader's scope. `limit_s` bounds each statement. `only_takeable` leaves out what the
    automatic clean-up may not take, which could otherwise fill a group's rows."""
    keys = [_Key(org, namespace, g, limit_s, only_takeable) for g in groups]
    found = dict(zip(groups, await asyncio.gather(*map(_group, keys)), strict=True))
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

    set_query_tag(OP)
    # The org's work, as a call's own statement is: its quota key and its key in the pools'
    # tenant reserve.
    set_quota_key(org_quota_key(key.org))
    tenant_pool.set_key(key.org)
    try:
        found = await _judge(key)
    except Exception as e:  # noqa: BLE001 — a group that fails must not take the others' rows
        log.warning("%s: %s of %s/%s was not read: %s", OP, key.group, key.org, key.namespace, e)
        found = _Found(unread=True)
    _kept.put(key, found, ttl_s=KEEP_FAILED_S if found.unread else KEEP_S)
    return found


async def _judge(key: _Key) -> _Found:
    org, namespace, group, limit_s, only_takeable = key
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
        only_takeable=only_takeable,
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


async def standing(
    org: str,
    namespace: str,
    group: Group,
    rows: Sequence[ReportRow],
    wanted: int,
    *,
    takes: Callable[[MemoryRow], bool] = lambda head: True,
) -> tuple[list[tuple[ReportRow, MemoryRow]], int]:
    """The first `wanted` of `rows` that the group still lists and whose head now `takes`
    keeps, each with that head, and how many of those passed on the way are neither.

    The heads are read by key, whatever the request may read, and `still_listed` is their
    label test: a head that carries a removal entry is not `cleanable`, and the label
    condition leaves out no other row of the namespace itself, so every head kept here is
    one every reader of the namespace may read, under any audience. The report reads no
    shadow."""
    found: list[tuple[ReportRow, MemoryRow]] = []
    left = 0
    # A small `wanted` can follow many rows `takes` leaves out: still few reads.
    for batch in batched(rows, max(wanted, _HEADS_A_READ)):
        keys = [(org, namespace, r.agent, r.user_id, r.session_id, r.memory_key) for r in batch]
        heads = await memory_rows_by_identity_keys(keys)
        for row, key in zip(batch, keys, strict=True):
            head = heads.get(key)
            if head is None or not still_listed(group, row, head) or not takes(head):
                left += 1
            else:
                found.append((row, head))
                if len(found) == wanted:
                    return found, left
    return found, left


def _scoped(found: Report) -> tuple[dict[Group, list[ReportRow]], dict[Group, int]]:
    """The rows of each group the request may read, and how many each has. A total past the
    rows held counts rows whose user it does not say."""
    scope = request_scope()
    rows = {
        g: [r for r in listed if row_in_read_scope(scope, r.user_id, r.session_id)]
        for g, listed in found.rows.items()
    }
    return rows, {g: len(rows[g]) if scope.narrowed else found.totals[g] for g in rows}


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
    rows, totals = _scoped(found)
    out = MemoryCleanUpOutput(
        may_expire=window is None,
        why_not="" if window is None else WHY_NOT_EXPIRE,
        receipts_since=found.receipts_since,
    )
    if group:
        ahead = [r for r in rows[group] if after is None or position(group, r) > after]
        # One past the page tells whether another follows.
        listed, left = await standing(org, namespace, group, ahead, input.limit + 1)
        totals[group] -= left
        page = listed[: input.limit]
        out.rows = [_wire(group, row, head) for row, head in page]
        if len(listed) > input.limit:
            out.next_cursor = _encoded(position(group, page[-1][0]), bound)
    out.groups = [CleanUpGroup(group=g, total=total) for g, total in totals.items()]
    return out


async def misleading_memories(
    org: str, namespace: str, limit: int, caller: Caller
) -> tuple[int, bool, list[Entry]]:
    """The worklist's `MISLEADING_MEMORY` kind: the report's first group inside the caller's
    read scope, the most misleading first. Each waits since its row was last written: the
    report keeps no time of a label. An entry holds no text of its memory."""
    group: Group = "misleading"
    found = await report(org, namespace, (group,))
    if found.unread:
        raise BackendUnavailableError("the clean-up report could not be read", operation=OP)
    rows, totals = _scoped(found)
    total = totals[group]
    capped = request_scope().narrowed and len(found.rows[group]) < found.totals[group]
    if limit == 0:
        return total, capped, []
    listed, left = await standing(org, namespace, group, rows[group], limit)
    entries = [
        Entry(
            kind=MISLEADING_MEMORY,
            target_kind="memory",
            target_key=row.memory_key,
            agent=row.agent,
            ref=row.memory_id,
            revision=None,
            state="open",
            label=row.memory_key,
            waiting_since=version_time(head.version),
        )
        for row, head in listed
    ]
    return total - left, capped, entries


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
        source_class=copied_class(fenced_class(head.source_class)),
    )

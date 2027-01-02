"""Captures land in loom.memory after their answer.

Under the ClickHouse authority `observe.record` answers once its row is an entry of
loom.capture_inbox (`server.memory.store.capture_inbox`). The row then lands through the
checked insert every loom.memory write takes, inside `refusals.landing_captures`, and the
entry is deleted. Who lands entries, what a refused or a failed landing does and which
captures may queue: docs/architecture/memory-architecture.md#the-capture-inbox.
"""

from __future__ import annotations

import json
import logging
import math
import time
from collections.abc import Iterator, Sequence
from dataclasses import dataclass, field
from itertools import batched, zip_longest
from typing import Any, Final

from server.core import instances, pg
from server.core.ch_errors import retry_may_pass
from server.core.errors import (
    BackendUnavailableError,
    ErasureUnfinished,
    ValidationError,
    status_and_detail,
)
from server.core.log_every import LogEvery
from server.core.repo_base import _CHClient, _default_client
from server.core.ttl_cache import TtlCache
from server.memory.app import after_write, blacklist_guard
from server.memory.domain import observation_tags, protection, review_policy
from server.memory.store import capture_inbox, protection_gate, refusals, write_fence
from server.memory.store.capture_inbox import Entry
from server.memory.store.inserts import insert_memory_versions
from server.observability import metrics

log = logging.getLogger(__name__)

# The `loom.memory.drops` stage of a capture refused for good: a drop stage, not an LLM stage.
DROP_STAGE: Final = "capture_landing"
_SESSION_ENTRIES = 2000  # not a setting: the entries one read of `land_session` lands
# A landing left for later meets every capture while the store refuses; one line a minute.
_LEFT = LogEvery(60.0)
# How long after a capture's own landing was left this process writes its org's captures
# before the answer: what held it likely holds the next, which would fill the inbox.
# not a setting: longer than a landing, shorter than an outage worth noticing.
_UNQUEUED_S = 30.0
_unqueued: TtlCache[str, bool] = TtlCache(_UNQUEUED_S, name="capture.unqueued", maxsize=10_000)


class _Blacklisted(ValidationError):
    """A blacklist pattern added while the capture waited matches it."""

    def __init__(self, pattern_id: str) -> None:
        super().__init__(f"matches blacklist pattern {pattern_id!r}")
        self.pattern_id = pattern_id


@dataclass
class Landed:
    """What a landing did with its entries."""

    landed: int = 0
    refused: int = 0
    left: int = 0
    # Of `left`, the rows left by an error that may pass, such as an unfinished erasure or a
    # store that does not answer now: not those left by an error that may be their own
    # (`_may_be_own`), which a later landing meets again, nor those left untried.
    waiting: int = 0
    # Orgs with captures left behind an unfinished erasure, and orgs with captures left by
    # another error.
    erasing: set[str] = field(default_factory=set)
    failing: set[str] = field(default_factory=set)
    # Orgs whose later entries this landing leaves untried (`_leave`).
    stopped: set[str] = field(default_factory=set)


async def may_queue(row: dict[str, Any]) -> bool:
    """Whether a capture of `row` may answer once it is an inbox entry; the cases it may not
    are in docs/architecture/memory-architecture.md#the-capture-inbox."""
    if pg.enabled() or review_policy.shared_scope(row) or _unqueued.get(str(row["org"])):
        return False
    return await instances.fleet_at_cached(capture_inbox.MIGRATION)


def refused_for_good(e: BaseException) -> bool:
    """Whether the write refused the rows for good: a 4xx answer other than a timeout or a
    rate limit."""
    got = status_and_detail(e)
    status = got[0] if got else 500
    return 400 <= status < 500 and status not in (408, 429)


def _may_be_own(e: BaseException) -> bool:
    """Whether the error that failed a write may be one of its rows' own: it has no status
    and a retry would not pass it (`retry_may_pass`)."""
    return status_and_detail(e) is None and not retry_may_pass(e)


async def _refuse_blacklisted(entries: Sequence[Entry]) -> None:
    """Refuse the write when a blacklist pattern matches an entry now on the texts its
    request matched (`observation_tags.blacklist_texts`): a pattern added while it waited.
    `land` then writes the rows one by one and drops that one (`_refuse`)."""
    with blacklist_guard.whole_checks():
        for entry in entries:
            value = json.loads(str(entry.row["value"]))
            for text in observation_tags.blacklist_texts(value, entry.row["tags"]):
                hit = await blacklist_guard.find_match(
                    org=entry.org, namespace=entry.namespace, value=text
                )
                if hit is not None:
                    raise _Blacklisted(hit.pattern_id)


async def _write(entries: Sequence[Entry], ch: _CHClient) -> None:
    await _refuse_blacklisted(entries)
    judgment = (
        protection_gate.judged_as_agent() if entries[0].judged else protection.exempt("capture")
    )
    # The earliest acceptance: an erasure requested since any of them refuses the write, and
    # `land` then tries its rows one by one. Inside `unanswered()` a refusal offers no review
    # request: nobody waits on this answer.
    earliest = min(e.accepted_at for e in entries)
    with refusals.landing_captures(earliest), judgment, protection.unanswered():
        await insert_memory_versions([e.row for e in entries], ch=ch)


async def _try_landing(entries: Sequence[Entry], ch: _CHClient) -> Exception | None:
    """Write `entries` and delete them; the error that failed the write, if one did."""
    try:
        await _write(entries, ch)
    except Exception as e:  # noqa: BLE001 — `land` leaves or refuses the entries
        return e
    await capture_inbox.delete([entry.key for entry in entries], ch=ch)
    return None


async def _refuse(entry: Entry, e: Exception, ch: _CHClient) -> None:
    """Drop the entry, counted once it is deleted: a failed delete leaves it to be refused
    again later."""
    log.info(
        "a capture's landing is refused for good (org %s, entry %s): %s", entry.org, entry.key, e
    )
    await capture_inbox.delete([entry.key], ch=ch)
    reason = "blacklisted" if isinstance(e, _Blacklisted) else "refused"
    metrics.record_memory_drop(stage=DROP_STAGE, reason=reason)
    if isinstance(e, _Blacklisted):
        await blacklist_guard.note_hit(e.pattern_id, org=entry.org, namespace=entry.namespace)


def _leave(entries: Sequence[Entry], e: Exception, out: Landed, *, settled: bool = False) -> None:
    """Leave `entries` for a later landing. An error that may pass stops their org too,
    unless a row of the same write landed or was refused (`settled`): the org joins
    `out.stopped`, whose later entries `land` leaves untried."""
    org = entries[0].org
    out.left += len(entries)
    if not _may_be_own(e):
        out.waiting += len(entries)
        if not settled:
            out.stopped.add(org)
    if isinstance(e, ErasureUnfinished):
        out.erasing.add(org)
    else:
        out.failing.add(org)
    since = _LEFT.count(org)
    if since is not None:
        log.warning(
            "captures left in loom.capture_inbox for a later landing (landings by org since "
            "the last line: %s); the last, of org %s, entries %s: %s",
            dict(since),
            org,
            [entry.key for entry in entries],
            e,
        )


def _batches(entries: Sequence[Entry]) -> Iterator[tuple[Entry, ...]]:
    """`entries` by org, namespace and judgment, up to `write_fence.ROWS_PER_WRITE` a
    write: every group's first write, in the order of the group's first entry, then every
    group's second, and so on, so one org's backlog does not hold back another org's oldest
    rows."""
    groups: dict[tuple[str, str, bool], list[Entry]] = {}
    for entry in entries:
        groups.setdefault((entry.org, entry.namespace, entry.judged), []).append(entry)
    writes = [batched(group, write_fence.ROWS_PER_WRITE) for group in groups.values()]
    for parts in zip_longest(*writes):
        yield from filter(None, parts)


async def land(
    entries: Sequence[Entry], *, ch: _CHClient | None = None, until: float = math.inf
) -> Landed:
    """Land `entries` (`_batches`). A write refused for good, or failed by an error with no
    status that a retry would not pass (`retry_may_pass`), is tried again row by row: what
    failed it may be one row's alone, and the others land. A row refused for good is
    dropped. Rows that fail otherwise are left for a later landing. When their error may
    pass and no row of their write landed or was refused, the org's later entries are left
    untried, since what holds one most likely holds the rest; an error that may be a row's
    own stops nothing. Rows due at or past `until` (`time.monotonic()`) are left untried. A
    failed delete raises: the entry is landed or refused again later, the same way."""
    ch = ch or _default_client()
    out = Landed()
    for part in _batches(entries):
        if part[0].org in out.stopped or time.monotonic() >= until:
            out.left += len(part)
            continue
        error = await _try_landing(part, ch)
        if error is None:
            out.landed += len(part)
            continue
        for_good = refused_for_good(error)
        if len(part) > 1 and (for_good or _may_be_own(error)):
            await _land_alone(part, ch, until, out)
        elif for_good:
            await _refuse(part[0], error, ch)
            out.refused += 1
        else:
            _leave(part, error, out)
    return out


async def _land_alone(part: Sequence[Entry], ch: _CHClient, until: float, out: Landed) -> None:
    """Land each row of `part` in a write of its own. The rows that fail otherwise than for
    good are left, each with its own error (`_leave`): a row failing beside rows that landed
    or were refused fails for a reason of its own, and stops no other entry of its org."""
    failed: list[tuple[Entry, Exception]] = []
    settled = False
    for entry in part:
        if time.monotonic() >= until:
            out.left += 1
        elif (row_error := await _try_landing((entry,), ch)) is None:
            out.landed += 1
            settled = True
        elif refused_for_good(row_error):
            await _refuse(entry, row_error, ch)
            out.refused += 1
            settled = True
        else:
            failed.append((entry, row_error))
    for entry, error in failed:
        _leave([entry], error, out, settled=settled)


async def _land_accepted(entry: Entry) -> None:
    """Land a capture after its answer. One left, whatever the error, has its org's
    captures written before the answer here for `_UNQUEUED_S`."""
    try:
        out = await land([entry])
    except Exception as e:  # noqa: BLE001 — the sweep lands an entry whose delete failed
        log.warning("an inbox entry was not deleted: %s", e)
        return
    if out.left:
        _unqueued.put(entry.org, True)


def schedule(entry: Entry) -> None:
    """Land `entry` in a step after the request's answer, in the request's context."""
    after_write.schedule(_land_accepted(entry), name="observe.land")


async def land_session(
    *, org: str, namespace: str, agent: str, user_id: str, session_id: str
) -> None:
    """Land the inbox entries of one session, oldest first, a read at a time. One left by an
    error that may pass (`Landed.waiting`) raises: the caller would read the session without
    it. An entry left by an error that may be its own (`_may_be_own`) does not: a later
    landing meets the same error. It stays in the inbox, and the sweep's `left` reports it.
    Nothing in Postgres mode."""
    if pg.enabled():
        return
    while True:
        entries = await capture_inbox.of_session(
            org=org,
            namespace=namespace,
            agent=agent,
            user_id=user_id,
            session_id=session_id,
            limit=_SESSION_ENTRIES,
        )
        out = await land(entries)
        if out.waiting:
            raise BackendUnavailableError("the session's captures could not land yet; retry")
        # Entries left stay the oldest, and the next read returns them first: a full read
        # that lands or refuses nothing ends the loop.
        if len(entries) < _SESSION_ENTRIES or not (out.landed or out.refused):
            return

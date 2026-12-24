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
from dataclasses import dataclass
from itertools import batched
from typing import Any

from fastapi import HTTPException

from server.auth import machines
from server.core import pg
from server.core.ch_errors import retry_may_pass
from server.core.errors import status_and_detail
from server.core.log_every import LogEvery
from server.core.repo_base import _CHClient, _default_client
from server.core.ttl_cache import TtlCache
from server.memory.app import after_write, blacklist_guard
from server.memory.domain import observation_tags, protection, review_policy
from server.memory.store import capture_inbox, protection_gate, refusals
from server.memory.store.capture_inbox import Entry
from server.memory.store.inserts import insert_memory_versions
from server.observability import metrics

log = logging.getLogger(__name__)

# Rows of one write: each takes its key fence and one refusal stripe of each scope, as
# `observe.crystallize`'s writes do.
# not a setting: the fences one write holds.
_ROWS_PER_WRITE = 16
# The entries one read of `land_session` lands.
# not a setting: the rows one read returns.
_SESSION_ENTRIES = 2000
# A landing left for later meets every capture while the store refuses; one line a minute.
_LEFT = LogEvery(60.0)
# How long an org whose landing was left for later writes its captures before the answer, as
# without the inbox: what held that landing most likely holds the next, and the org's
# captures would wait in the inbox and fill it for every org.
# not a setting: longer than a landing, shorter than an outage worth noticing.
_UNQUEUED_S = 30.0
_unqueued: TtlCache[str, bool] = TtlCache(_UNQUEUED_S, name="capture.unqueued", maxsize=10_000)
# The code of the checked insert's refusal of a value a blacklist pattern matches.
_BLACKLISTED = "BLACKLISTED"


@dataclass
class Landed:
    """What a landing did with its entries."""

    landed: int = 0
    refused: int = 0
    left: int = 0


async def may_queue(row: dict[str, Any]) -> bool:
    """Whether a capture of `row` may answer once it is an inbox entry; the cases it may not
    are in docs/architecture/memory-architecture.md#the-capture-inbox."""
    if pg.enabled() or review_policy.shared_scope(row) or _unqueued.get(str(row["org"])):
        return False
    return await machines.fleet_at_cached(capture_inbox.MIGRATION)


def refused_for_good(e: BaseException) -> bool:
    """Whether the write refused the rows for good: a 4xx answer other than a timeout or a
    rate limit."""
    got = status_and_detail(e)
    status = got[0] if got else 500
    return 400 <= status < 500 and status not in (408, 429)


async def _refuse_blacklisted(entries: Sequence[Entry]) -> None:
    """Refuse the write, as the checked insert does, when a blacklist pattern matches an
    entry now on the texts its request matched (`observation_tags.blacklist_texts`): a
    pattern added while it waited. `land` then writes the rows one by one and drops that
    one (`_refuse`)."""
    with blacklist_guard.whole_checks():
        for entry in entries:
            value = json.loads(str(entry.row["value"]))
            for text in observation_tags.blacklist_texts(value, entry.row["tags"]):
                hit = await blacklist_guard.find_match(
                    org=entry.org, namespace=entry.namespace, value=text
                )
                if hit is None:
                    continue
                message = f"matches blacklist pattern {hit.pattern_id!r} (scope={hit.scope})"
                detail = {"code": _BLACKLISTED, "message": message, "pattern_id": hit.pattern_id}
                raise HTTPException(422, detail)


async def _write(entries: Sequence[Entry], ch: _CHClient) -> None:
    await _refuse_blacklisted(entries)
    judged = (
        protection_gate.judged_as_agent() if entries[0].judged else protection.exempt("capture")
    )
    # The earliest acceptance: an erasure requested since any of them refuses the write, and
    # `land` then tries its rows one by one. Inside `unanswered()` a refusal offers no review
    # request: nobody waits on this answer.
    earliest = min(e.accepted_at for e in entries)
    with refusals.landing_captures(earliest), judged, protection.unanswered():
        await insert_memory_versions([e.row for e in entries], ch=ch)


async def _try_landing(entries: Sequence[Entry], ch: _CHClient) -> BaseException | None:
    """Write `entries` and delete them; the error that failed the write, if one did."""
    try:
        await _write(entries, ch)
    except Exception as e:  # noqa: BLE001 — `land` leaves or refuses the entries
        return e
    await capture_inbox.delete([entry.key for entry in entries], ch=ch)
    return None


async def _refuse(entry: Entry, e: BaseException, ch: _CHClient) -> None:
    """Drop the entry, counted once it is deleted: a failed delete leaves it to be refused
    again later."""
    log.info("a capture's landing is refused for good: %s", e)
    await capture_inbox.delete([entry.key], ch=ch)
    got = status_and_detail(e)
    detail = got[1] if got else {}
    blacklisted = isinstance(detail, dict) and detail.get("code") == _BLACKLISTED
    metrics.record_memory_drop(
        stage="capture_landing", reason="blacklisted" if blacklisted else "refused"
    )
    if blacklisted:
        await blacklist_guard.note_hit(detail["pattern_id"])


def _leave(entries: Sequence[Entry], e: BaseException, *, hold_org: bool) -> None:
    org = entries[0].org
    if hold_org:
        _unqueued.put(org, True)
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
    """`entries` by org, namespace and judgment, up to `_ROWS_PER_WRITE` a write, each
    group in the order of its first entry: given oldest first, the oldest land first."""
    groups: dict[tuple[str, str, bool], list[Entry]] = {}
    for entry in entries:
        groups.setdefault((entry.org, entry.namespace, entry.judged), []).append(entry)
    for group in groups.values():
        yield from batched(group, _ROWS_PER_WRITE)


async def land(
    entries: Sequence[Entry], *, ch: _CHClient | None = None, until: float = math.inf
) -> Landed:
    """Land `entries` (`_batches`). A write refused for good, or failed by an error with no
    status that a retry would not pass (`retry_may_pass`), is tried again row by row: what
    failed it may be one row's alone, and the others land. A row refused for good is
    dropped. Rows that fail otherwise are left for a later landing, and when no row of
    their write landed or was refused, the org's other entries too, since what holds one
    most likely holds the rest; a write of one row failed by an error that may be its own
    holds nothing. Rows due at or past `until` (`time.monotonic()`) are left untried. A
    failed delete raises: the entry is landed or refused again later, the same way."""
    ch = ch or _default_client()
    out = Landed()
    held_orgs: set[str] = set()
    for part in _batches(entries):
        if part[0].org in held_orgs or time.monotonic() >= until:
            out.left += len(part)
            continue
        error = await _try_landing(part, ch)
        if error is None:
            out.landed += len(part)
            continue
        failed, any_settled = list(part), False
        maybe_one_row = status_and_detail(error) is None and not retry_may_pass(error)
        if len(part) > 1 and (refused_for_good(error) or maybe_one_row):
            failed = []
            for entry in part:
                if time.monotonic() >= until:
                    out.left += 1
                elif (row_error := await _try_landing((entry,), ch)) is None:
                    out.landed += 1
                    any_settled = True
                elif refused_for_good(row_error):
                    await _refuse(entry, row_error, ch)
                    out.refused += 1
                    any_settled = True
                else:
                    failed.append(entry)
                    error = row_error
        elif refused_for_good(error):
            await _refuse(part[0], error, ch)
            out.refused += 1
            continue
        if failed:
            # A row failing beside rows that landed or were refused, or alone by an error
            # that may be its own, fails for a reason of its own.
            hold_org = not any_settled and (len(part) > 1 or not maybe_one_row)
            _leave(failed, error, hold_org=hold_org)
            if hold_org:
                held_orgs.add(part[0].org)
            out.left += len(failed)
    return out


async def _land_accepted(entry: Entry) -> None:
    try:
        await land([entry])
    except Exception as e:  # noqa: BLE001 — the sweep lands an entry whose delete failed
        log.warning("an inbox entry was not deleted: %s", e)


def schedule(entry: Entry) -> None:
    """Land `entry` in a step after the request's answer, in the request's context."""
    after_write.schedule(_land_accepted(entry), name="observe.land")


async def land_session(
    *, org: str, namespace: str, agent: str, user_id: str, session_id: str
) -> bool:
    """Land the inbox entries of one session, oldest first, a read at a time until one is
    left for later or none is left; whether one was left. Nothing in Postgres mode."""
    if pg.enabled():
        return False
    while True:
        entries = await capture_inbox.of_session(
            org=org,
            namespace=namespace,
            agent=agent,
            user_id=user_id,
            session_id=session_id,
            limit=_SESSION_ENTRIES,
        )
        if (await land(entries)).left:
            return True
        # Every entry read is deleted, so the next read starts after.
        if len(entries) < _SESSION_ENTRIES:
            return False

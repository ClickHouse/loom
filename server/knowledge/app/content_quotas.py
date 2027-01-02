"""The quotas a content namespace's writer checks in its batch
(docs/architecture/content-shards.md#quotas). Postgres mode only: ClickHouse-only and Loom
Lite never import this module.

An org's content namespaces are held to its documents limit (`org_quota`, its own or
`org_default_max_documents`), to `content_org_max_bytes` stored and to
`content_org_max_written_bytes_per_hour` written in a UTC hour, checked against its usage as
this process last read it plus what this process's batches committed since: its live
documents, the running count of its namespaces plus what `loom.org_usage_counts` counts of
its other namespaces; its stored bytes at each shard's newest metered hour; and the bytes
its writers wrote in the current hour. A process reads an org's usage once every
`content_quota_read_seconds`, in a task of its own that the writer's bucket start waits for
and a batch only starts, so no batch sends a statement for it, and an org can pass a limit
by what other processes write in that time. A shard write checks its whole call against the
same usage before it sends its batch (`refuse_call`), waiting for a read that is due when
the call adds a document or bytes. The read counts under the org's key in the pools' tenant
reserve and sends no quota key, as a writer's batch sends none: a content shard meters a
select with one as that org's search CPU. A read that fails is tried again after
`content_quota_retry_seconds`, twice that after the next failure, up to the read interval.
"""

from __future__ import annotations

import asyncio
import itertools
import logging
import math
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta

from server.core import background, ch, content_directory, org_quota, tenant_pool
from server.core.errors import QuotaExceededError, RateLimitedError
from server.core.ttl_cache import TtlCache
from server.knowledge.domain import content_metering as cm
from server.knowledge.domain.content_batch import Entry, Refusal, StoredHead
from server.knowledge.store import content_metering as store
from server.settings import settings

log = logging.getLogger(__name__)

# Numbers each read that lands, whatever its org: a number names one read in the process,
# also after its org left `_orgs` and came back.
_reads = itertools.count(1)


@dataclass
class _Org:
    """This process's view of an org's usage."""

    # As last read plus what its batches committed since; None until a read lands.
    usage: cm.Usage | None = None
    # The number of the read that landed last (`last_read`); 0 until one lands.
    read: int = 0
    # The UTC hour whose bytes `usage.written_bytes` counts.
    hour: datetime | None = None
    # When the next read is due, on the monotonic clock.
    due: float = 0.0
    # The wait after the last failed read; 0 after one that landed.
    backoff: float = 0.0
    # The read running, if any.
    reading: asyncio.Task[None] | None = None


_orgs: TtlCache[str, _Org] = TtlCache(
    math.inf,
    name="knowledge.content_quota_usage",
    # not a setting: a guard on process memory; an org dropped from it is only read again
    maxsize=10_000,
)


def _of(org: str) -> _Org:
    found = _orgs.get(org)
    if found is None:
        found = _Org()
        _orgs.put(org, found)
    return found


async def read(org: str, hour: datetime) -> cm.Usage:
    """`org`'s usage, read now, with the bytes it wrote in `hour`: one statement on each
    shard that holds its content namespaces, all at once, and its count of documents in
    other namespaces."""
    org_id, places = await content_directory.org_places(org)

    async def on_shard(shard: int, ns_ids: list[int]) -> dict[int, tuple[int, int, int]]:
        client = await content_directory.writer_client(shard)
        return await store.usage(client, org_id or 0, ns_ids, hour)

    # An org with no content namespace has no id and no shard.
    found = await asyncio.gather(*(on_shard(s, n) for s, n in places.items())) if org_id else []
    rows = [r for usage in found for r in usage.values()]
    elsewhere = await org_quota.counted_usage(org, org_quota.DOCUMENTS)
    return cm.Usage(
        sum(docs for docs, _, _ in rows) + (elsewhere or 0),
        sum(size for _, size, _ in rows),
        sum(wrote for _, _, wrote in rows),
    )


async def _refresh(org: str, state: _Org) -> None:
    ch.set_query_tag("content_quotas")
    tenant_pool.set_key(org)
    hour = store.this_hour()
    try:
        usage = await read(org, hour)
    except Exception as e:  # noqa: BLE001 — a failed read leaves the last one; the next waits
        state.backoff = (
            min(2 * state.backoff, settings.content_quota_read_seconds)
            if state.backoff
            else settings.content_quota_retry_seconds
        )
        state.due = time.monotonic() + state.backoff
        log.warning("content quotas: usage of an org unread: %s: %s", type(e).__name__, e)
        return
    state.usage, state.hour, state.backoff = usage, hour, 0.0
    state.read = next(_reads)
    state.due = time.monotonic() + settings.content_quota_read_seconds


def _refreshing(org: str, state: _Org) -> asyncio.Task[None]:
    """The read of `org`'s usage that runs, started when none does."""
    if state.reading is None or state.reading.done():
        # A task of the process's own: the read belongs to no batch.
        state.reading = background.detached_task(_refresh(org, state), name=f"content-quotas:{org}")
    return state.reading


async def prime(org: str) -> None:
    """Read `org`'s usage when its next read is due: what a writer's bucket start waits for.
    A read that fails is logged, and the org's batches check what was read before, or
    nothing, until a later read lands."""
    state = _of(org)
    if time.monotonic() >= state.due:
        # Shielded: a start that gives up leaves the read to the batches after it.
        await asyncio.shield(_refreshing(org, state))


def limits(org: str) -> cm.Limits:
    return cm.Limits(
        documents=org_quota.limit(org, org_quota.DOCUMENTS),
        stored_bytes=settings.content_org_max_bytes,
        written_bytes_per_hour=settings.content_org_max_written_bytes_per_hour,
    )


def _usage_in(state: _Org, hour: datetime) -> cm.Usage | None:
    """`state`'s usage with the bytes written in `hour`: none once the hour turned."""
    if state.usage is None or state.hour == hour:
        return state.usage
    return replace(state.usage, written_bytes=0)


def refused(
    org: str,
    entries: Sequence[Entry],
    refusals: Sequence[Refusal | None],
    docs: Mapping[bytes, Sequence[StoredHead]],
) -> dict[int, Refusal]:
    """The refusal of each of `entries` that the org's quotas refuse, by index
    (`content_metering.past_quota`), of those `refusals` leaves admitted; erasure steps
    and a speaker erasure's rewrites (`Entry.quota_exempt`) never. Checked against the
    usage this process last read plus what its batches committed since (`committed`); the
    check itself counts nothing. The org's next read starts here when it is due, with no
    wait: nothing is refused while the org was never read."""
    state = _of(org)
    if time.monotonic() >= state.due:
        _refreshing(org, state)
    usage = _usage_in(state, store.this_hour())
    if usage is None:
        return {}
    adds = [
        None
        if r is not None or e.erasure or e.quota_exempt
        else (cm.entry_documents(e, docs.get(e.doc_key, [])), cm.entry_bytes(e))
        for e, r in zip(entries, refusals, strict=True)
    ]
    return cm.past_quota(usage, limits(org), adds)


async def refuse_call(
    org: str, entries: Sequence[Entry], docs: Mapping[bytes, Sequence[StoredHead]]
) -> None:
    """Refuse a whole call of `entries` that would take the org past a quota, before its
    batch is sent, as main's commit refuses a call that takes the org past its documents
    limit (`usage_counts.apply`): QuotaExceededError for the documents the call adds in all,
    as main counts them, or the error of the first entry whose bytes the batch would refuse
    (`refused`). Checked against the org's usage as this process read it, read first when
    its read is due (`prime`); a writer that counts more since refuses by entry. A call
    that adds no document and no bytes, as a bulk delete, is never refused and reads
    nothing."""
    adds = [(cm.entry_documents(e, docs.get(e.doc_key, [])), cm.entry_bytes(e)) for e in entries]
    if all(n <= 0 and size <= 0 for n, size in adds):
        return
    await prime(org)
    usage = _usage_in(_of(org), store.this_hour())
    if usage is None:
        return
    limit = limits(org)
    documents = sum(n for n, _ in adds)
    if documents > 0 and limit.documents and usage.documents + documents > limit.documents:
        measured_at = datetime.now(UTC).isoformat()
        raise QuotaExceededError(
            org_quota.DOCUMENTS, limit.documents, usage.documents, documents, measured_at
        )
    by_bytes = cm.past_quota(usage, replace(limit, documents=0), [(0, size) for _, size in adds])
    if by_bytes:
        first = min(by_bytes)
        raise exceeded(org, by_bytes[first], entries[first])


def exceeded(org: str, refusal: Refusal, e: Entry) -> QuotaExceededError | RateLimitedError:
    """The error a batch's quota refusal of `e` answers: the unit it would pass, the org's
    limit on it and what `e` adds, with the org's usage as this process last read it, left
    out where it read none (the refusing writer may run on another process). 409
    `QUOTA_EXCEEDED` for what the org holds; 429 `RATE_LIMITED` for the bytes it may write
    in a UTC hour, which frees itself as the hour turns, with a wait until then."""
    hour = store.this_hour()
    state = _orgs.get(org)
    usage = None if state is None else _usage_in(state, hour)
    limit = limits(org)
    now = datetime.now(UTC)
    if refusal is Refusal.QUOTA_WRITTEN_BYTES:
        adding = cm.entry_bytes(e)
        left = int((hour + timedelta(hours=1) - now.replace(tzinfo=None)).total_seconds())
        return RateLimitedError(
            f"this org may write {limit.written_bytes_per_hour} bytes of document text an "
            f"hour, and {adding} more would pass it: retry once the hour turns",
            retry_after_s=max(left, 1),
            reason="written_bytes_per_hour",
            limit=limit.written_bytes_per_hour,
            adding=adding,
            **({} if usage is None else {"usage": usage.written_bytes}),
        )
    unit = refusal.value.removeprefix("quota_exceeded:")
    if refusal is Refusal.QUOTA_DOCUMENTS:
        used = None if usage is None else usage.documents
        return QuotaExceededError(unit, limit.documents, used, 1, now.isoformat())
    used = None if usage is None else usage.stored_bytes
    return QuotaExceededError(unit, limit.stored_bytes, used, cm.entry_bytes(e), now.isoformat())


def last_read(org: str) -> int:
    """The number of the last read of `org`'s usage that landed in this process: what a
    batch takes before its first insert and gives `committed`."""
    return _of(org).read


def committed(org: str, documents: int, wrote: int, *, read_before: int) -> None:
    """Add what a committed batch changed to this process's view of `org`'s usage, kept
    until the next read: `documents` more live documents (fewer when negative) and `wrote`
    more text bytes, stored and written this hour. `read_before` is `last_read` as the batch
    took it before its first insert: a read that landed since may count the batch already,
    so then only fewer documents are counted, and no added ones or bytes, which errs toward
    admitting either way. A batch that raises adds nothing, so its retry is checked as it
    was; whatever of it landed counts from the next read."""
    state = _of(org)
    hour = store.this_hour()
    usage = _usage_in(state, hour)
    if usage is None:
        return
    if state.read != read_before:
        documents, wrote = min(documents, 0), 0
    state.usage = cm.Usage(
        usage.documents + documents, usage.stored_bytes + wrote, usage.written_bytes + wrote
    )
    state.hour = hour


def seed(org: str, usage: cm.Usage) -> None:
    """Test hook: `usage` as this process's read of `org`, made now."""
    state = _of(org)
    state.usage, state.hour, state.read = usage, store.this_hour(), next(_reads)
    state.due = time.monotonic() + settings.content_quota_read_seconds

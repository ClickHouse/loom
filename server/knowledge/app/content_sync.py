"""What the sync of a source in a content namespace adds under the Postgres authority
(docs/architecture/content-shards.md#backpressure): its turns pause on its org's backlog,
and each holds one of its org's turn slots. The sync and request workers' passes take this
module as their content gate (`source_sync.ContentGate`), so the sync, which most of the
knowledge plane imports, reads the content directory only through it.

A pass reads which of its sources' namespaces are content namespaces (`placed`), then the
backlogs of their orgs (`pauses`), once. An org's sync pauses while its embedding backlog
passes `content_embed_backlog_pause_hours` of its share of the drain, or its oldest open
extraction job has waited `content_extract_backlog_pause_hours`:

- the embedding backlog is the org's queue rows on its shards under each namespace's serving
  model over the rows the drain settled for it per hour (the `embed_queue_settled` measure
  the drain meters by the minute), on each shard in the minutes since its oldest such row
  there was queued, over the last hour at most, and leaving out a shard read over less than
  a drain pass (`content_embed_drain_pass_seconds`, `content_backpressure.backlog_hours`). A
  switch's backfill, queued under the new model alone, is not counted: new writes drain
  ahead of it and its chunks have serving vectors, so a pause for it would hold back the
  org's sync and protect nothing. Nor is a row under a serving model this process cannot
  embed, which waits for its switch's flip: a namespace switching away from one counts the
  rows the writer queued under the new model instead, beside one under the serving model
  (the switch queues its own there at its own time), and one waiting for its switch counts
  none (`content_backpressure.backlog_models`). An org whose daily token budget is spent
  (`embed_drain.budget_spent`) is not paused for it: its chunks wait for the budget and stay
  lexical;
- the extraction backlog is the age of the org's oldest open job of the ingest and
  transcribe lanes that a run could take (`pg_jobs.oldest_open`).

An org whose backlog, or whose spend against its budget, cannot be read pauses
(`content_backpressure.UNREAD`), logged; the pass goes on with the other orgs.

A turn then takes one of its org's `content_sync_org_turns` slots (`turn_slot`), each a
lease `content-turn-slot:<org>:<n>` renewed while the turn runs: the claim is counted across
the cell, and a killed holder's slot frees when its lease lapses.

A mirror turn of a source whose permission evidence is a feed, into a content namespace,
takes its feed part from here too (`turn_feed`, `permission_feeds.turn_feed`).

A source in any other namespace keeps main's sync: no slot and no pause. Nor does a pass
pause a mirrored source: its copies' reads need a permission listing younger than
`knowledge_source_acl_stale_seconds`, which a paused turn would let lapse. ClickHouse-only
and Lite have no content namespace, and `placed` answers none there with no statement.
"""

from __future__ import annotations

import logging
import math
import random
from collections.abc import AsyncIterator, Collection, Iterable
from contextlib import AsyncExitStack, asynccontextmanager
from datetime import datetime
from typing import Final

from server.core import content_directory, leases
from server.core.datetimes import to_naive_utc, utc_now
from server.knowledge.app import embed_drain, permission_feeds
from server.knowledge.domain.content_backpressure import (
    EMBEDDING,
    EXTRACTION,
    UNREAD,
    Pause,
    backlog_hours,
    backlog_models,
    read_from,
)
from server.knowledge.domain.sources import TURN_LEASE_TTL_S, KnowledgeSource
from server.knowledge.store import embed_queue, pg_jobs
from server.knowledge.store.ingestions import Lane
from server.settings import settings

log = logging.getLogger(__name__)

LEASE = "content-turn-slot"
LEASE_KINDS: Final = (LEASE,)


async def placed(sources: Iterable[KnowledgeSource]) -> set[tuple[str, str]]:
    """The (org, namespace) of `sources` that are content namespaces."""
    return await content_directory.placed((s.org, s.namespace) for s in sources)


# The permission feed a mirror turn's listing goes with (`source_sync.ContentGate`).
turn_feed = permission_feeds.turn_feed


async def _embedding_backlog(org: str) -> float:
    """`org`'s embedding backlog in hours of its share, one statement on each shard that
    holds a namespace of its with backlog rows (`backlog_models`)."""
    org_id, places = await content_directory.org_models(org)
    if org_id is None:
        return 0.0
    now = to_naive_utc(utc_now())
    refusal = settings.content_model_refusal
    shards: list[tuple[int, int, datetime]] = []
    for shard, namespaces in places.items():
        counted = {
            ns_id: which
            for ns_id, models, retired in namespaces
            if (which := backlog_models(models, retired, refusal)) is not None
        }
        if not counted:
            continue
        client = await content_directory.writer_client(shard)
        found = await embed_queue.backlog(client, org_id, counted, read_from(now))
        if found.oldest is not None:
            shards.append((found.queued, found.settled, found.oldest))
    return backlog_hours(shards, now, float(settings.content_embed_drain_pass_seconds))


async def _extraction_backlog(orgs: Collection[str]) -> dict[str, float]:
    """The hours each org of `orgs` with one has had its oldest open extraction job open."""
    now = to_naive_utc(utc_now())
    oldest: dict[str, datetime] = {}
    for lane in (Lane.INGEST, Lane.TRANSCRIBE):
        for (_, org), at in (await pg_jobs.oldest_open(lane, refused=[], orgs=orgs)).items():
            if org not in oldest or at < oldest[org]:
                oldest[org] = at
    return {org: (now - at).total_seconds() / 3600 for org, at in oldest.items()}


async def pauses(orgs: Collection[str]) -> dict[str, Pause]:
    """The orgs of `orgs` whose sync turns of sources in content namespaces pause, each with
    the first bound its backlog passes: extraction, then embedding. An org whose backlog
    cannot be read pauses as unread (`UNREAD`): every org when the extraction lanes cannot
    be, else that org alone, as does one whose spend against its daily budget cannot be."""
    if not orgs:
        return {}
    out: dict[str, Pause] = {}
    extract_bound = float(settings.content_extract_backlog_pause_hours)
    try:
        extraction = await _extraction_backlog(orgs)
    except Exception as e:  # noqa: BLE001 — an unread backlog pauses its orgs, not the pass
        log.warning("content_sync: the extraction backlog is unread, its orgs wait: %s", e)
        return {org: Pause(UNREAD, math.inf, extract_bound) for org in orgs}
    for org, hours in extraction.items():
        if hours > extract_bound:
            out[org] = Pause(EXTRACTION, hours, extract_bound)
    embed_bound = float(settings.content_embed_backlog_pause_hours)
    for org in sorted(set(orgs) - out.keys()):
        try:
            if await embed_drain.budget_spent(org):
                continue
            hours = await _embedding_backlog(org)
        except Exception as e:  # noqa: BLE001 — an unread backlog or spend pauses its org alone
            log.warning("content_sync: the embedding backlog of %s is unread, it waits: %s", org, e)
            out[org] = Pause(UNREAD, math.inf, embed_bound)
            continue
        if hours > embed_bound:
            out[org] = Pause(EMBEDDING, hours, embed_bound)
    return out


def _slots(org: str) -> list[str]:
    """`org`'s turn slot names, from one drawn at random, so the processes that take them
    spread over them."""
    n = int(settings.content_sync_org_turns)
    start = random.randrange(n)
    return [f"{LEASE}:{org}:{(start + i) % n}" for i in range(n)]


@asynccontextmanager
async def turn_slot(org: str) -> AsyncIterator[bool]:
    """One of `org`'s turn slots, held and renewed for the block; False, with none held,
    while the cell's turns of the org hold every one. Each is tried once, without waiting. A
    slot lost during the block cancels it, as the source's own turn lease does."""
    async with AsyncExitStack() as stack:
        for name in _slots(org):
            try:
                await stack.enter_async_context(leases.cluster_lease(name, ttl_s=TURN_LEASE_TTL_S))
            except leases.LeaseBusy:
                continue
            yield True
            return
        yield False

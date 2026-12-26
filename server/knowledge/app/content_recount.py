"""The daily recount of content namespaces' term counts
(docs/architecture/content-shards.md#the-daily-recount).

A batch writes its `term_df` deltas with an insert deduplication token, which holds only
within the table's deduplication window, so a writer that recovers from a crash or an
`outcome_unknown` batch, an erasure step that retries, and an erasure that writes heads with
no count correction mark the namespace (`store.content_postings.mark_recount`). For each
marked namespace of each content shard, a pass:

1. reads the shard's clock and a fingerprint of the namespace's `term_df`, then the
   corrections that bring `term_df` to a count of the postings of the namespace's live
   versions (`store.content_postings.recount`);
2. waits `knowledge_content_recount_settle_s`, longer than a writer's batch takes from its
   first row insert, its deltas among them, to its head insert;
3. writes them only when no head row of the namespace was inserted within that wait of the
   read, before or after it, and the fingerprint is unchanged: a batch in flight at the read
   had its deltas counted and not its versions, and a count inserted since the read (a late
   retry, another process's pass) is not in the corrections. Otherwise the mark stays for
   the next pass;
4. inserts the corrections, then clears the mark, so a pass killed between the two leaves
   the namespace marked and the next pass finds nothing to correct.

It holds no lease. The corrections' token names the namespace, the fingerprint and the
corrections, so passes of several processes that read the same counts insert their
corrections once, and one that read before another's insert finds the fingerprint changed.
It adds no mutation: it inserts corrections."""

from __future__ import annotations

import asyncio
import hashlib
from collections.abc import Collection, Sequence
from dataclasses import dataclass, field

from server.core import ch, content_directory, content_placement, org_registry
from server.knowledge.domain.content_postings import TermCount
from server.knowledge.store import content_postings as store
from server.settings import settings
from server.workers import pass_context


@dataclass
class Result:
    # Namespaces whose counts were read again and found or made exact.
    recounted: int = 0
    # Namespaces whose heads changed around the read: their marks stay.
    unsettled: int = 0
    # The `term_df` rows inserted as corrections.
    corrections: int = 0

    def as_dict(self) -> dict[str, int]:
        return {
            "recounted": self.recounted,
            "unsettled": self.unsettled,
            "corrections": self.corrections,
        }


@dataclass
class _Read:
    client: ch.ContentShardClient
    mark: store.Mark
    read_ms: int
    fingerprint: int
    corrections: list[TermCount] = field(default_factory=list)


def token(found: _Read) -> str:
    """The corrections' deduplication token: the namespace, the fingerprint of the counts
    they correct and the corrections, so passes that read the same counts insert them
    once."""
    digest = hashlib.sha256(repr(sorted(found.corrections)).encode()).hexdigest()[:32]
    m = found.mark
    return f"term_df:recount:{m.org_id}:{m.ns_id}:{found.fingerprint}:{digest}"


async def _marked(c: ch.ContentShardClient, refused: Collection[str]) -> list[store.Mark]:
    """The shard's marks of namespaces it serves whose org takes work now."""
    found = [m for m in await store.marks(c) if org_registry.takes_work(m.org, refused)]
    if not found:
        return []
    served: list[store.Mark] = []
    for org_id in sorted({m.org_id for m in found}):
        mine = [m for m in found if m.org_id == org_id]
        placed = await content_placement.rows(c, org_id, [m.ns_id for m in mine])
        for m in mine:
            row = placed.get(m.ns_id)
            if row is not None and row.state not in content_placement.MOVED_STATES:
                served.append(m)
    return served


async def read(c: ch.ContentShardClient, mark: store.Mark) -> _Read:
    """Step 1: the shard's clock and the fingerprint, then the namespace's corrections."""
    read_ms = await store.now_ms(c)
    found = await store.fingerprint(c, mark.org_id, mark.ns_id)
    return _Read(c, mark, read_ms, found, await store.recount(c, mark.org_id, mark.ns_id))


async def _settled(found: _Read) -> bool:
    settle_ms = int(settings.knowledge_content_recount_settle_s * 1000)
    c, m = found.client, found.mark
    if await store.heads_since(c, m.org_id, m.ns_id, found.read_ms - settle_ms):
        return False
    return await store.fingerprint(c, m.org_id, m.ns_id) == found.fingerprint


async def apply(found: _Read, result: Result) -> None:
    """Steps 3 and 4 for one namespace read at least the settle time ago."""
    if not await _settled(found):
        result.unsettled += 1
        return
    if found.corrections:
        await store.insert_term_counts(found.client, found.corrections, token(found))
        result.corrections += len(found.corrections)
    await store.clear_mark(found.client, found.mark)
    result.recounted += 1


async def recount(shards: Sequence[int] | None = None) -> Result:
    """One pass over `shards`, every registered content shard by default."""
    result = Result()
    refused = await org_registry.work_refused()
    if refused is None:
        return result
    if shards is None:
        shards = sorted((await content_directory.registry()).shards)
    reads: list[_Read] = []
    for shard in shards:
        pass_context.check_stop()
        try:
            c = await content_directory.client(shard)
            for mark in await _marked(c, refused):
                reads.append(await read(c, mark))
        except Exception as e:  # noqa: BLE001 — one unreachable shard must not stop the others
            pass_context.note_failure(e, f"content shard {shard}")
    if not reads:
        pass_context.mark_idle()
        return result
    await asyncio.sleep(settings.knowledge_content_recount_settle_s)
    for found in reads:
        pass_context.check_stop()
        try:
            await apply(found, result)
        except Exception as e:  # noqa: BLE001 — one namespace's failure must not stop the others
            pass_context.note_failure(e, f"content namespace {found.mark.ns_id}")
    return result


__all__ = ["Result", "apply", "read", "recount", "token"]

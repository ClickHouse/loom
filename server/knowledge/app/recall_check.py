"""The recall check of content vector search
(docs/architecture/content-shards.md#the-recall-check). Postgres mode only: ClickHouse-only
and Loom Lite keep main's vector paths and never call this module.

Each process samples the searches it serves by request id (`offer`), about
`content_recall_sample_share` of them, and keeps each sampled slice that probed lists in
memory, its query vector included, never written anywhere. Off the request path, one at a
time, it ranks each sample's exact top 10 on the shard's search service, reading around
the cache (`vector_codes.truth`), and counts in the shard's `metering` row of the slice how
many of the results the search's top 10 should have held it found
(`vector_lists.recall_counts`). Nothing but those counts is kept.

A daily pass (`adjust`, the `content_recall` worker) reads each slice's counts since its
last training or raise, over `content_recall_window_days`, and raises the probes of a slice
whose recall@10 is below `content_recall_floor` in its `probes` mark, which searches read
with the slices' plan and the trainer reads to train the slice again. The new generation's
complete row clears the mark. The pass writes nothing else, and its next run computes the
mark again from the counts.
"""

from __future__ import annotations

import asyncio
import logging
import secrets
from collections import deque
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass
from uuid import UUID

import numpy as np

from server.core import background, ch, content_directory, org_registry, request_work
from server.core.logging_config import request_id_var
from server.knowledge.domain import vector_lists
from server.knowledge.domain.access_groups import AccessScope
from server.knowledge.domain.vector_lists import Key, Rescored, Slice
from server.knowledge.store import vector_codes as store
from server.knowledge.store.vector_codes import PROBES, LegQuery
from server.settings import settings
from server.workers import pass_context

log = logging.getLogger(__name__)

# Keys this process's choice by request id, so a caller cannot pick a request id that is
# sampled.
_SALT = secrets.token_bytes(16)


@dataclass(frozen=True)
class Sample:
    """A sampled search's read of one slice: its shard and names, the probes it read the
    slice at, its query under the slice's model, the caller's access, the slice's
    candidates it rescored, and its 10th best rescored score over every slice (None for
    fewer)."""

    shard: int
    org: str
    org_id: int
    namespace: str
    slice: Slice
    query: np.ndarray
    scope: AccessScope
    shown: frozenset[UUID]
    found: frozenset[Key]
    kth: float | None


_pending: deque[Sample] = deque()
_checking: asyncio.Task[None] | None = None


def offer(
    org: str,
    org_id: int,
    slices: Mapping[int, Sequence[Slice]],
    namespaces: Mapping[int, str],
    queries: Mapping[str, LegQuery],
    scope: AccessScope,
    rescored: Sequence[Rescored],
    *,
    shown: Collection[UUID] = (),
) -> int:
    """Offer a finished search for the recall check: each slice it probed (`slices`, by
    shard), named by `namespaces` (by ns_id), with the queries it ran (`queries`, by model)
    and its rescored candidates. A search the choice by request id leaves out, one marked
    by a mirror leg, a mirror namespace's slice and a slice read whole are not kept, and
    neither is any past `content_recall_pending` samples. The samples kept."""
    request_id = request_id_var.get()
    if not request_id or request_work.mirror_marked():
        return 0
    if not vector_lists.sampled(request_id, settings.content_recall_sample_share, _SALT):
        return 0
    kth = vector_lists.kth_score(r.score for r in rescored)
    kept = 0
    for shard, read in sorted(slices.items()):
        for s in read:
            if not s.probes or s.ns_id not in scope.ordinary:
                continue
            if len(_pending) >= settings.content_recall_pending:
                log.info("recall check: %d samples pending, one left out", len(_pending))
                return kept
            found = frozenset(
                r.candidate.key
                for r in rescored
                if r.candidate.shard == shard and r.candidate.ns_id == s.ns_id
            )
            _pending.append(
                Sample(
                    shard,
                    org,
                    org_id,
                    namespaces[s.ns_id],
                    s,
                    queries[s.model].vector,
                    scope,
                    frozenset(shown),
                    found,
                    kth,
                )
            )
            kept += 1
    if kept:
        _start()
    return kept


def _start() -> None:
    global _checking
    if _checking is None or _checking.done():
        _checking = background.detached_task(_check_pending(), name="content_recall_check")


async def _check_pending() -> None:
    """Check the pending samples one at a time, until none is left."""
    ch.set_query_tag("content_recall_check")
    while _pending:
        sample = _pending.popleft()
        try:
            await check(sample)
        except Exception as e:  # noqa: BLE001 — one sample's check must not stop the others
            log.warning("recall check of shard %d failed: %s", sample.shard, type(e).__name__)


async def check(sample: Sample) -> tuple[int, int]:
    """Rank `sample`'s exact top 10 and count it in the slice's `metering` rows: the results
    the search's top 10 should have held, and those it found. A sample that should have
    held none is not counted."""
    truth = await _truth(sample)
    wanted, hits = vector_lists.recall_counts(truth, sample.found, sample.kth)
    if wanted:
        await _count(sample, wanted, hits)
    return wanted, hits


async def _truth(sample: Sample) -> list[tuple[Key, float]]:
    """On the shard's search service, as every search statement."""
    sql, params = store.truth_sql(
        sample.org_id,
        sample.slice.ns_id,
        sample.slice.model,
        sample.query,
        sample.scope,
        depth=vector_lists.RESCORE_DEPTH,
        shown=sample.shown,
    )
    return await store.truth(await content_directory.search_client(sample.shard), sql, params)


async def _count(sample: Sample, wanted: int, hits: int) -> None:
    """On the shard's writer service, which takes every insert."""
    rows = store.recall_rows(
        sample.org_id,
        sample.slice.ns_id,
        {"org": sample.org, "namespace": sample.namespace},
        wanted=wanted,
        hits=hits,
        probes=sample.slice.probes,
    )
    await (await content_directory.writer_client(sample.shard)).insert("metering", rows)


@dataclass
class Result:
    # Slices whose window held enough samples to be judged.
    judged: int = 0
    # Slices whose probes were raised.
    raised: int = 0

    def as_dict(self) -> dict[str, int]:
        return {"judged": self.judged, "raised": self.raised}


async def adjust(shards: Sequence[int] | None = None) -> Result:
    """One daily pass over `shards`, every registered content shard by default."""
    result = Result()
    refused = await org_registry.work_refused()
    if refused is None:
        return result
    if shards is None:
        shards = sorted((await content_directory.registry()).shards)
    for shard in shards:
        pass_context.check_stop()
        try:
            await _adjust_shard(shard, refused, result)
        except Exception as e:  # noqa: BLE001 — one unreachable shard must not stop the others
            pass_context.note_failure(e, f"content shard {shard}")
    if not result.raised:
        pass_context.mark_idle()
    return result


async def _adjust_shard(shard: int, refused: Collection[str], result: Result) -> None:
    """Raise the probes of each slice of `shard` whose window is below the floor. On the
    writer service: the pass writes the marks its reads decide."""
    client = await content_directory.writer_client(shard)
    for w in await store.recall_windows(client, settings.content_recall_window_days):
        if w.samples >= settings.content_recall_min_samples:
            result.judged += 1
        probes = vector_lists.raised_probes(
            w,
            floor=settings.content_recall_floor,
            min_samples=settings.content_recall_min_samples,
            growth=settings.content_recall_probe_growth,
        )
        if probes is None or not org_registry.takes_work(w.org, refused):
            continue
        names = {"org": w.org, "namespace": w.namespace}
        await client.insert(
            "pass_marks", [store.mark_row(w.org_id, w.ns_id, names, PROBES, probes=probes)]
        )
        result.raised += 1
        log.info("recall check raised slice %d of shard %d to %d probes", w.ns_id, shard, probes)


def pending() -> int:
    """The samples this process holds."""
    return len(_pending)


__all__ = ["Result", "Sample", "adjust", "check", "offer", "pending"]

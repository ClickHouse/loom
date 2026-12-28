"""The recall check of content vector search: sampled searches' exact top 10 counted per
slice, and a daily pass that raises the probes of a slice below the floor
(docs/architecture/content-shards.md#the-recall-check). Postgres mode only: ClickHouse-only
and Loom Lite keep main's vector paths and never call this module.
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
from server.knowledge.domain.vector_lists import Key, RecallWindow, Rescored, Slice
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
    """A sampled search's read of one slice, held in memory only."""

    shard: int
    org: str
    org_id: int
    namespace: str
    # The slice as the search read it: its serving model and the probes it read.
    slice: Slice
    # The query under the slice's model, and the caller's access.
    query: np.ndarray
    scope: AccessScope
    shown: frozenset[UUID]
    # The slice's candidates the search rescored.
    found: frozenset[Key]
    # The search's 10th best rescored score over every slice, None for fewer.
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
    and its rescored candidates. Returns how many samples were kept: none for a search the
    choice by request id leaves out or a mirror leg marked, and none for a mirror
    namespace's slice, a slice read whole or a slice past `content_recall_pending`."""
    request_id = request_id_var.get()
    if not request_id or request_work.mirror_marked():
        return 0
    if not vector_lists.sampled(request_id, settings.content_recall_sample_share, _SALT):
        return 0
    kth = vector_lists.kth_score(r.score for r in rescored)
    probed = [
        (shard, s)
        for shard, read in sorted(slices.items())
        for s in read
        if s.probes and s.ns_id in scope.ordinary
    ]
    room = max(0, settings.content_recall_pending - len(_pending))
    if len(probed) > room:
        log.info("recall check: %d samples pending, %d left out", len(_pending), len(probed) - room)
    for shard, s in probed[:room]:
        found = frozenset(
            r.candidate.key
            for r in rescored
            if r.candidate.shard == shard and r.candidate.ns_id == s.ns_id
        )
        _pending.append(
            Sample(
                shard=shard,
                org=org,
                org_id=org_id,
                namespace=namespaces[s.ns_id],
                slice=s,
                query=queries[s.model].vector,
                scope=scope,
                shown=frozenset(shown),
                found=found,
                kth=kth,
            )
        )
    if _pending:
        _start()
    return min(len(probed), room)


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
    held none, or whose top 10 is past `content_recall_truth_rows`, is not counted."""
    truth = await _truth(sample)
    if truth is None:
        log.info("recall check: slice %d of shard %d not ranked", sample.slice.ns_id, sample.shard)
        return 0, 0
    wanted, hits = vector_lists.recall_counts(truth, sample.found, sample.kth)
    if wanted:
        await _count(sample, wanted, hits)
    return wanted, hits


async def _truth(sample: Sample) -> list[tuple[Key, float]] | None:
    """On the shard's search service, as every search statement: the slice's best rows,
    as many as the caller's readable share needs, then more while too few were readable,
    up to `content_recall_truth_rows`. None past it."""
    client = await content_directory.search_client(sample.shard)
    s = sample.slice
    stats = await store.slice_stats(
        client, sample.org_id, {s.ns_id: s.model}, sample.scope, shown=sample.shown
    )
    share = stats[s.ns_id].share if s.ns_id in stats else 1.0
    if not share:
        return []
    depth, most = vector_lists.RESCORE_DEPTH, settings.content_recall_truth_rows
    rows = min(most, vector_lists.truth_rows(share))
    while True:
        sql, params = store.truth_sql(
            sample.org_id,
            s.ns_id,
            s.model,
            sample.query,
            sample.scope,
            rows=rows,
            depth=depth,
            shown=sample.shown,
        )
        found, ranked = await store.truth(
            client, sql, params, ns_id=s.ns_id, threads=settings.content_recall_truth_threads
        )
        if len(found) >= depth or ranked < rows:
            return found
        if rows >= most:
            return None
        # The share the ranked rows showed, a readable row past them where none was.
        rows = min(most, vector_lists.truth_rows(max(len(found), 1) / ranked))


async def _count(sample: Sample, wanted: int, hits: int) -> None:
    """On the shard's writer service, which takes every insert."""
    rows = store.recall_rows(
        sample.org_id,
        sample.slice.ns_id,
        sample.slice.model,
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
    # Slices with samples in their window, too few to be judged.
    unjudged: int = 0
    # Slices whose probes were raised.
    raised: int = 0

    def as_dict(self) -> dict[str, int]:
        return {"judged": self.judged, "unjudged": self.unjudged, "raised": self.raised}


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


async def _serving(windows: Sequence[RecallWindow]) -> dict[tuple[str, str], str]:
    """The serving model of each namespace of `windows`, by (org, namespace), from the
    content directory; a namespace it leaves out has none."""
    names: dict[str, set[str]] = {}
    for w in windows:
        names.setdefault(w.org, set()).add(w.namespace)
    serving = {}
    for org, namespaces in sorted(names.items()):
        placed = (await content_directory.resolve(org, sorted(namespaces))).placed
        serving.update({(org, n): e.models[0] for n, e in placed.items() if e.models})
    return serving


async def _adjust_shard(shard: int, refused: Collection[str], result: Result) -> None:
    """Raise the probes of each slice of `shard` whose window under its serving model is
    below the floor. On the writer service: the pass writes the marks its reads decide."""
    client = await content_directory.writer_client(shard)
    windows = await store.recall_windows(client, settings.content_recall_window_days)
    serving = await _serving(windows)
    for w in windows:
        # A window of another model, the one a change of model left, raises nothing.
        if serving.get((w.org, w.namespace)) != w.model:
            continue
        if w.samples < settings.content_recall_min_samples:
            result.unjudged += 1
            continue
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

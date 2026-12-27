"""The daily recount of content namespaces' term counts
(docs/architecture/content-shards.md#the-daily-recount).

A marked namespace is recounted a term range at a time. Each range is read twice, the
second read at least `knowledge_content_recount_settle_s` after the first, and only the
corrections both reads find are written, so a batch caught between its count insert and its
head insert at one read moves nothing. The mark is cleared once every range has read alike
twice; a namespace a pass leaves unfinished is resumed by the next pass at the range it
stopped at."""

from __future__ import annotations

import asyncio
import hashlib
import json
import math
import time
from collections.abc import Collection, Sequence
from dataclasses import dataclass

from server.core import ch, content_directory, content_placement, org_registry
from server.knowledge.domain.content_postings import TermCount
from server.knowledge.store import content_postings as store
from server.knowledge.store.content_postings import LAST_TERM
from server.settings import settings
from server.workers import pass_context

Corrections = dict[tuple[int, int], tuple[int, int]]


@dataclass
class Result:
    # Namespaces whose every term range read alike twice: their marks are cleared.
    recounted: int = 0
    # Term ranges whose two reads differed: a later pass reads them again.
    unsettled: int = 0
    # The `term_df` rows inserted as corrections.
    corrections: int = 0
    # The age in seconds of the oldest mark the pass leaves standing.
    oldest_mark_s: int = 0

    def as_dict(self) -> dict[str, int]:
        return {
            "recounted": self.recounted,
            "unsettled": self.unsettled,
            "corrections": self.corrections,
            "oldest_mark_s": self.oldest_mark_s,
        }


@dataclass
class _Marked:
    """A marked namespace of one shard as a pass works through it."""

    shard: int
    client: ch.ContentShardClient
    mark: store.Mark
    # Its `placement` row's generation, which must stay `active` for the pass to write.
    generation: int
    # The first term of the range the pass starts at, and of the first range not yet read
    # alike twice.
    start: int = 0
    next: int = 0
    # A read failed, or the namespace may no longer be written: the pass leaves it.
    stopped: bool = False
    cleared: bool = False

    @property
    def key(self) -> tuple[int, int, int]:
        return (self.shard, self.mark.org_id, self.mark.ns_id)


@dataclass
class _Range:
    """A term range's first read."""

    ns: _Marked
    lo: int
    hi: int
    read_at: float
    corrections: Corrections


async def _marked(shard: int, c: ch.ContentShardClient, refused: Collection[str]) -> list[_Marked]:
    """The shard's marks of `active` namespaces whose org takes work now."""
    found = [m for m in await store.marks(c) if org_registry.takes_work(m.org, refused)]
    out: list[_Marked] = []
    for org_id in sorted({m.org_id for m in found}):
        mine = [m for m in found if m.org_id == org_id]
        placed = await content_placement.rows(c, org_id, [m.ns_id for m in mine])
        for m in mine:
            row = placed.get(m.ns_id)
            if row is not None and row.state == "active":
                out.append(_Marked(shard, c, m, row.generation))
    return out


async def _writable(ns: _Marked) -> bool:
    """Read just before a write: the org still takes work and the namespace's `placement`
    row is still `active` at the generation the pass read."""
    if not org_registry.takes_work(ns.mark.org, await org_registry.work_refused()):
        return False
    m = ns.mark
    row = (await content_placement.rows(ns.client, m.org_id, [m.ns_id])).get(m.ns_id)
    return row is not None and row.state == "active" and row.generation == ns.generation


def _resume(marked: list[_Marked]) -> list[_Marked]:
    """`marked` in walk order from where the last pass left its cursor, the namespace it
    left unfinished starting at its next range when its mark is the same."""
    try:
        cursor = json.loads(pass_context.resume_cursor() or "{}")
    except ValueError:
        cursor = {}
    at = tuple(cursor.get("at") or ())
    order = sorted(marked, key=lambda ns: ns.key)
    i = next((i for i, ns in enumerate(order) if ns.key >= at), 0)
    order = order[i:] + order[:i]
    first = order[0]
    if first.key == at and first.mark.ins_time.isoformat() == cursor.get("marked"):
        first.start = first.next = int(cursor.get("next", 0))
    return order


def _leave_cursor(order: list[_Marked], cut: _Marked | None) -> None:
    """Where the next pass starts: at the namespace whose first reads ran out of time
    (`cut`), at its next range, so a namespace no one pass can read keeps its progress; when
    every namespace had its turn, at the first one the pass left unfinished. A namespace the
    pass stopped on waits for the walk to come round again."""
    left = [ns for ns in order if not ns.cleared and not ns.stopped]
    ns = cut if cut is not None and not cut.stopped else (left[0] if left else None)
    if ns is None:
        shard, org_id, ns_id = order[-1].key
        pass_context.set_cursor(json.dumps({"at": [shard, org_id, ns_id + 1]}))
        return
    cursor = {"at": list(ns.key), "marked": ns.mark.ins_time.isoformat(), "next": ns.next}
    pass_context.set_cursor(json.dumps(cursor))


async def _read(ns: _Marked, lo: int, hi: int) -> Corrections:
    rows = await store.recount(ns.client, ns.mark.org_id, ns.mark.ns_id, lo, hi)
    return {(r.term, r.bucket): (r.chunks, r.postings) for r in rows}


async def _first_reads(order: list[_Marked]) -> tuple[list[_Range], _Marked | None]:
    """Each range's first read, in walk order, while the pass can still give the second
    reads the settle wait and as long again as the first reads took; and the namespace the
    time ran out on, if it did."""
    budget = (pass_context.time_left() - settings.knowledge_content_recount_settle_s) / 2
    began = time.monotonic()
    longest = 0.0
    ranges: list[_Range] = []
    for ns in order:
        try:
            m = ns.mark
            count = await store.postings_count(ns.client, m.org_id, m.ns_id)
            parts = max(1, math.ceil(count / settings.knowledge_content_recount_range_postings))
            width = -(-(LAST_TERM + 1) // parts)
            lo = ns.start
            while lo <= LAST_TERM:
                if time.monotonic() - began + longest > budget:
                    return ranges, ns
                pass_context.check_stop()
                hi = min(lo + width - 1, LAST_TERM)
                read_at = time.monotonic()
                ranges.append(_Range(ns, lo, hi, read_at, await _read(ns, lo, hi)))
                longest = max(longest, time.monotonic() - read_at)
                lo = hi + 1
        except Exception as e:  # noqa: BLE001 — one namespace's failure must not stop the others
            ns.stopped = True
            pass_context.note_failure(e, f"content namespace {ns.mark.ns_id}")
    return ranges, None


def _token(ns: _Marked, lo: int, rows: list[TermCount]) -> str:
    """The corrections' deduplication token: the namespace, the range and the corrections,
    so a retried insert of them adds nothing."""
    digest = hashlib.sha256(repr(sorted(rows)).encode()).hexdigest()[:32]
    return f"term_df:recount:{ns.mark.org_id}:{ns.mark.ns_id}:{lo}:{digest}"


async def _second_read(r: _Range, result: Result) -> None:
    """Read the range again and write the corrections both reads found. The namespace's
    progress moves past the range only when the reads agree on every key."""
    ns, m = r.ns, r.ns.mark
    again = await _read(ns, r.lo, r.hi)
    agreed = [
        TermCount(m.org_id, m.ns_id, term, bucket, *found)
        for (term, bucket), found in r.corrections.items()
        if again.get((term, bucket)) == found
    ]
    if agreed:
        if not await _writable(ns):
            ns.stopped = True
            return
        await store.insert_term_counts(ns.client, agreed, _token(ns, r.lo, agreed))
        result.corrections += len(agreed)
    if again != r.corrections:
        result.unsettled += 1
    elif ns.next == r.lo:
        ns.next = r.hi + 1


async def recount(shards: Sequence[int] | None = None) -> Result:
    """One pass over `shards`, every registered content shard by default."""
    result = Result()
    refused = await org_registry.work_refused()
    if refused is None:
        return result
    if shards is None:
        shards = sorted((await content_directory.registry()).shards)
    marked: list[_Marked] = []
    for shard in shards:
        pass_context.check_stop()
        try:
            marked += await _marked(shard, await content_directory.client(shard), refused)
        except Exception as e:  # noqa: BLE001 — one unreachable shard must not stop the others
            pass_context.note_failure(e, f"content shard {shard}")
    if not marked:
        pass_context.mark_idle()
        return result
    order = _resume(marked)
    ranges, cut = await _first_reads(order)
    for r in ranges:
        if r.ns.stopped:
            continue
        wait = r.read_at + settings.knowledge_content_recount_settle_s - time.monotonic()
        await asyncio.sleep(max(wait, 0.0))
        pass_context.check_stop()
        try:
            await _second_read(r, result)
        except Exception as e:  # noqa: BLE001 — one namespace's failure must not stop the others
            r.ns.stopped = True
            pass_context.note_failure(e, f"content namespace {r.ns.mark.ns_id}")
        _leave_cursor(order, cut)
    for ns in order:
        if ns.next <= LAST_TERM or ns.stopped:
            continue
        try:
            if await _writable(ns):
                await store.clear_mark(ns.client, ns.mark)
                ns.cleared = True
                result.recounted += 1
        except Exception as e:  # noqa: BLE001 — one namespace's failure must not stop the others
            pass_context.note_failure(e, f"content namespace {ns.mark.ns_id}")
    _leave_cursor(order, cut)
    left = [ns.mark.age_s for ns in order if not ns.cleared]
    result.oldest_mark_s = max(left, default=0)
    if left:
        pass_context.mark_behind()
    return result


__all__ = ["Result", "recount"]

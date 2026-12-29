"""The term statistics refresh (docs/architecture/content-shards.md#term-statistics).

Each content shard's `term_changes` holds, by hour, the terms each `term_df` insert
touched. A pass gives the shards turns in rounds, each turn an even share of the time
left. A turn takes the shard's oldest settled hour. The pass ends when no shard has one
left or its time runs out.

A turn reads its hour's changed terms in pages, in key order. One shard statement reads a
page with each namespace's placement and its `term_df` counts. One insert writes the rows
of the page's `active` namespaces to the cell's `loom.content_term_stats`, with each
namespace's corpus row, so the slice's stamp moves with its terms.

When the turn ends, the hour's partition is dropped. What the hour still owes is carried
first: the keys after the last page, when the turn ran out of time, go to a partition one
second later, which the next turn reads first; the keys of an org that takes no work go to
the current hour. A page read twice writes the same rows, since it reads the current
counts."""

from __future__ import annotations

import time
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from server.core import ch, content_directory, org_registry
from server.knowledge.domain.content_postings import CORPUS_TERM
from server.knowledge.store import content_term_stats as store
from server.knowledge.store.content_term_stats import Key
from server.settings import settings
from server.workers import pass_context

# not a setting: the keys one shard statement reads and one insert writes; the shard picks
# them, so no list of them is bound
PAGE = 10_000


@dataclass
class Result:
    # Hours copied whole and dropped.
    hours: int = 0
    # Hours a turn's share of the pass cut short, their rest carried on.
    carried: int = 0
    # Rollup rows written, corpus rows among them.
    rows: int = 0
    # Orgs whose changes an hour carried on because the org takes no work now.
    held: int = 0
    # Slices whose rows were taken back: their namespace left `active` meanwhile.
    taken_back: int = 0

    def as_dict(self) -> dict[str, int]:
        return {
            "hours": self.hours,
            "carried": self.carried,
            "rows": self.rows,
            "held": self.held,
            "taken_back": self.taken_back,
        }


@dataclass
class _Pace:
    """The longest page of the pass so far, in seconds. A new page or turn starts only
    when twice that is left: room for the page and for the carry after it."""

    longest: float = 0.0

    def room(self, left: float) -> bool:
        return left > 2 * self.longest


@dataclass
class _Walk:
    """A turn's walk of one hour of a shard: the last key read, and the orgs it holds."""

    shard: int
    hour: store.Hour
    after: Key = store.START
    held: set[int] = field(default_factory=set)
    done: bool = False


def _row(r: Mapping[str, Any], shard: int) -> dict[str, Any]:
    """The rollup row of a page row, as `term_df` sums it: a mirror's terms count postings
    and no chunk. A term the slice no longer counts is written as deleted. The corpus row
    never is, even when it counts nothing, since its write time is the slice's stamp."""
    term, chunks, postings = int(r["term"]), int(r["chunks"]), int(r["postings"])
    return {
        "org": r["org"],
        "namespace": r["namespace"],
        "org_id": int(r["org_id"]),
        "term": term,
        "ns_id": int(r["ns_id"]),
        "shard": shard,
        "chunks": chunks,
        "postings": postings,
        "crossings": [(int(lv), int(b), int(n)) for lv, b, n in r["crossings"]],
        "is_deleted": int(term != CORPUS_TERM and chunks == 0 and postings == 0),
    }


async def _page(
    c: ch.ContentShardClient, walk: _Walk, refused: Collection[str], result: Result
) -> None:
    """Copy the walk's next page. A namespace that is not `active` with its org is not
    written; one whose org takes no work is held for the carry. After the write, a slice
    whose namespace left `active` meanwhile has its rows taken back, so no row of it
    outlives a step that deletes them once the namespace left."""
    rows = await store.page(c, walk.hour, walk.after, PAGE)
    out: list[dict[str, Any]] = []
    for r in rows:
        if not r["org"]:
            continue
        if org_registry.takes_work(r["org"], refused):
            out.append(_row(r, walk.shard))
        else:
            walk.held.add(int(r["org_id"]))
    after = walk.after
    walk.done = sum(int(r["paged"]) for r in rows) < PAGE
    if rows:
        last = rows[-1]
        walk.after = (int(last["org_id"]), int(last["ns_id"]), int(last["term"]))
    if not out:
        return
    await store.write(out)
    result.rows += len(out)
    written = {(r["org_id"], r["ns_id"]): r["org"] for r in out}
    left = await store.left_active(c, walk.hour, after, walk.after)
    for org_id, ns_id in sorted(written.keys() & left):
        await store.take_back(written[org_id, ns_id], org_id, ns_id, walk.shard)
        result.taken_back += 1


async def _turn(
    shard: int, until: float, refused: Collection[str], pace: _Pace, result: Result
) -> bool:
    """Walk the shard's oldest settled hour, a page at least, until it is copied or `until`
    (monotonic) leaves no room for another page, carry on what it still owes and drop it.
    True when the shard has a settled hour left."""
    c = await content_directory.writer_client(shard)
    hours = await store.settled_hours(c, settings.knowledge_content_term_stats_settle_s)
    if not hours:
        return False
    walk = _Walk(shard, hours[0])
    while True:
        pass_context.check_stop()
        started = time.monotonic()
        await _page(c, walk, refused, result)
        pace.longest = max(pace.longest, time.monotonic() - started)
        if walk.done or not pace.room(until - time.monotonic()):
            break
    if not walk.done or walk.held:
        await store.carry(c, walk.hour, walk.after, sorted(walk.held), rest=not walk.done)
    await store.drop_hour(c, walk.hour)
    if walk.done:
        result.hours += 1
    else:
        result.carried += 1
    result.held += len(walk.held)
    return len(hours) > 1 or not walk.done


async def refresh_namespace(
    c: ch.ContentShardClient, entry: content_directory.Entry, shard: int, *, replaced: int = 0
) -> int:
    """A restored namespace's rollup, written whole from the `term_df` of shard `shard`
    (behind `c`) before the namespace serves: its rows of `shard`, and of the shard
    `replaced` a whole shard's restore replaced, taken back first, then a row of every term
    it counts and its corpus row, a page at a time. The refresh leaves a namespace out while
    it is not `active` and drops its changes, so what a restore's replay and recount wrote
    reaches the rollup only so. The rows written."""
    for old in sorted({shard, replaced} - {0}):
        await store.take_back(entry.org, entry.org_id, entry.ns_id, old)
    names = {"org": entry.org, "namespace": entry.namespace}
    start, written, corpus = 0, 0, False
    while True:
        rows = await store.namespace_page(c, entry.org_id, entry.ns_id, start, PAGE)
        out = [_row({**r, **names}, shard) for r in rows]
        corpus = corpus or any(r["term"] == CORPUS_TERM for r in out)
        if not corpus and len(rows) < PAGE:
            empty = {"org_id": entry.org_id, "ns_id": entry.ns_id, "term": CORPUS_TERM}
            out.append(_row({**empty, **names, "chunks": 0, "postings": 0, "crossings": []}, shard))
        if out:
            await store.write(out)
            written += len(out)
        if len(rows) < PAGE:
            return written
        start = int(rows[-1]["term"]) + 1


async def refresh(shards: Sequence[int] | None = None) -> Result:
    """One pass over `shards`, every registered content shard by default: rounds of turns,
    each taking an even share of the time the pass has left. A shard whose turn failed sits
    out the rest of the pass."""
    result = Result()
    refused = await org_registry.work_refused()
    if refused is None:
        return result
    if shards is None:
        shards = sorted((await content_directory.registry()).shards)
    pace = _Pace()
    turns = list(shards)
    failed = False
    while turns:
        later: list[int] = []
        for i, shard in enumerate(turns):
            pass_context.check_stop()
            left = pass_context.time_left()
            if not pace.room(left):
                # The next pass, after the behind interval, takes the rest. A shard whose
                # turn failed does not hold back the others' progress.
                pass_context.mark_behind(despite_failures=True)
                return result
            until = time.monotonic() + left / (len(turns) - i)
            try:
                if await _turn(shard, until, refused, pace, result):
                    later.append(shard)
            except Exception as e:  # noqa: BLE001 — one unreachable shard must not stop the others
                failed = True
                pass_context.note_failure(e, f"content shard {shard}")
        turns = later
    if not (result.hours or result.carried or result.held or failed):
        pass_context.mark_idle()
    return result

"""The daily recount of content namespaces' term counts and `metering` counts
(docs/architecture/content-shards.md#the-daily-recount).

A marked namespace is recounted a step at a time: a term range read in one statement, and
each heavy term in it read a document-key slice at a time. A step's corrections are written
once `knowledge_content_recount_settle_s` has passed since its reads, less the keys held by
a document written meanwhile: a batch between its count insert and its head insert at a
read makes those keys read wrong. A step during which any document was written is held:
its range is read again once the namespace's walk through its steps ends. A namespace's
sweep, its walks, may span passes; the mark is cleared when a walk holds nothing back. Each
pass starts after the namespace the last one ended on, so every marked namespace has its
turn, and reads the walks through held steps after every first walk.

A marked namespace's live documents are counted with a step of its walk, and the step's
check decides the count as it decides the step: a held step holds the count, which a later
step reads again, and the mark stays until a count is decided. Each mark comes with a mark
of its own for the namespace's chunks without a vector (`store.UNEMBEDDED`): once every
step's check is in, the pass counts those under the serving model of each such namespace
whose running count is not 0, in the time it has left, under the same settle wait, except
while any of its chunks is queued, and clears that mark once the count is decided. Each
count corrects the running count `metering` keeps of it."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import math
import time
from collections import deque
from collections.abc import Collection, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

from server.core import ch, ch_params, content_directory, content_placement, org_registry
from server.knowledge.domain import content_metering as cm
from server.knowledge.domain.content_postings import (
    LAST_TERM,
    RecountStep,
    TermCount,
    key_slices,
    recount_steps,
)
from server.knowledge.store import content_metering as metering_store
from server.knowledge.store import content_moves
from server.knowledge.store import content_postings as store
from server.knowledge.store.content_vectors import unembedded_metric
from server.settings import settings
from server.workers import pass_context

log = logging.getLogger(__name__)

Corrections = dict[tuple[int, int], tuple[int, int]]
# Term ranges, each as its first and last term.
Ranges = list[tuple[int, int]]
_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)
_WHOLE: Ranges = [(0, LAST_TERM)]
# A walk keeps this many runs of held steps at most; more are joined into one run from the
# first held term to the last.
# not a setting: it bounds a sweep's entry in the pass's cursor (`pass_context.MAX_CURSOR`)
_HELD_RUNS = 8


@dataclass
class Result:
    # Namespaces whose sweep ended with a walk that held nothing: their marks are cleared.
    recounted: int = 0
    # Corrections held back because a document written while the pass read them holds
    # their key: a later walk reads them again.
    held: int = 0
    # Steps held because a document was written while the pass read them, with or without
    # a correction held back.
    held_steps: int = 0
    # The `term_df` rows inserted as corrections.
    corrections: int = 0
    # The age in seconds of the oldest mark the pass leaves standing.
    oldest_mark_s: int = 0
    # The `metering` rows inserted as corrections of a namespace's documents or chunks
    # without a vector, and the counts held because a head was written while they read.
    counted: int = 0
    held_counts: int = 0

    def as_dict(self) -> dict[str, int]:
        return {
            "recounted": self.recounted,
            "held": self.held,
            "held_steps": self.held_steps,
            "corrections": self.corrections,
            "oldest_mark_s": self.oldest_mark_s,
            "counted": self.counted,
            "held_counts": self.held_counts,
        }


def _ms(at: datetime) -> int:
    """`at` in epoch milliseconds."""
    return (store.as_utc(at) - _EPOCH) // timedelta(milliseconds=1)


@dataclass
class _Marked:
    """A marked namespace of one shard as a pass works through it."""

    shard: int
    client: ch.ContentShardClient
    mark: store.Mark
    # Its `placement` row's generation, which must stay `active` for the pass to write.
    generation: int
    # The term ranges the sweep has still to read, in order: the whole term space, then the
    # ranges of the steps the walk through it held.
    todo: Ranges = field(default_factory=lambda: list(_WHOLE))
    # The ranges of the steps this walk held, adjacent ones joined.
    held: Ranges = field(default_factory=list)
    # The walk reads what an earlier one held.
    retry: bool = False
    # A statement failed, the namespace may no longer be written, or the pass has no time
    # for its next check: the pass leaves it.
    stopped: bool = False
    cleared: bool = False
    # The pass moved the sweep past a step.
    moved: bool = False
    # A step's read carried its count of live documents and waits for its check, and
    # that count is written, or found right: until then its mark stays.
    counting: bool = False
    counted: bool = False

    @property
    def key(self) -> tuple[int, int, int]:
        return (self.shard, self.mark.org_id, self.mark.ns_id)

    def passed(self, step: RecountStep, held: bool) -> None:
        """Move the sweep past `step`, keeping its range to read again when it is held; a
        walk that ends having held some is followed by one through what it held."""
        self.moved = True
        _, hi = self.todo[0]
        if step.hi < hi:
            self.todo[0] = (step.hi + 1, hi)
        else:
            del self.todo[0]
        if held:
            if self.held and self.held[-1][1] + 1 == step.lo:
                self.held[-1] = (self.held[-1][0], step.hi)
            else:
                self.held.append((step.lo, step.hi))
            if len(self.held) > _HELD_RUNS:
                self.held = [(min(r[0] for r in self.held), max(r[1] for r in self.held))]
        if not self.todo and self.held:
            self.todo, self.held, self.retry = self.held, [], True


@dataclass
class _Step:
    """A step as read, waiting for its check."""

    ns: _Marked
    step: RecountStep
    corrections: Corrections
    # When (the shard's clock, epoch milliseconds) its first statement was sent.
    began_ms: int
    # When (monotonic) a batch in flight at any of its reads has landed.
    due: float
    # The namespace's live documents and their `metering` sum, read with the step, which
    # its check decides as it decides the corrections.
    documents: store.Count | None = None


async def _marked(shard: int, c: ch.ContentShardClient, refused: Collection[str]) -> list[_Marked]:
    """Marks of `active` namespaces whose org takes work, skipping a namespace whose split
    off this shard has not dropped yet: its flip took the moved buckets out of the counts,
    and its drop marks it again."""
    found = [m for m in await store.marks(c) if org_registry.takes_work(m.org, refused)]
    if not found:
        return []
    waiting = await content_moves.undropped_from(shard)
    out: list[_Marked] = []
    for org_id in sorted({m.org_id for m in found}):
        mine = [m for m in found if m.org_id == org_id and (m.org, m.ns_id) not in waiting]
        if not mine:
            continue
        placed = await content_placement.rows(c, org_id, [m.ns_id for m in mine])
        for m in mine:
            row = placed.get(m.ns_id)
            if row is not None and row.state == "active":
                out.append(_Marked(shard, c, m, row.generation))
    return out


async def _writable(ns: _Marked) -> bool:
    """Read just before a write: the org still takes work and the namespace's `placement`
    row is still `active` at the generation the pass read."""
    m = ns.mark
    return await _writable_at(ns.client, m.org, m.org_id, m.ns_id, ns.generation)


async def _writable_at(
    c: ch.ContentShardClient, org: str, org_id: int, ns_id: int, generation: int
) -> bool:
    if not org_registry.takes_work(org, await org_registry.work_refused()):
        return False
    row = (await content_placement.rows(c, org_id, [ns_id])).get(ns_id)
    return row is not None and row.state == "active" and row.generation == generation


def _ranges(value: Any) -> Ranges:
    """A cursor's list of term ranges; ValueError for anything else."""
    if not isinstance(value, list):
        raise ValueError("not a list of term ranges")
    out = [(int(lo), int(hi)) for lo, hi in value]
    if not all(0 <= lo <= hi <= LAST_TERM for lo, hi in out):
        raise ValueError("not a list of term ranges")
    return out


def _resume(marked: list[_Marked]) -> list[_Marked]:
    """`marked` in the order the pass takes them, each with the sweep the cursor kept for it
    when its mark is the same: the first walks, then the walks through held steps, each
    from the namespace after the one the last pass ended on."""
    by_key = {ns.key: ns for ns in marked}
    sweeps = pass_context.resume_key("sweeps")
    for row in sweeps if isinstance(sweeps, list) else ():
        try:
            shard, org_id, ns_id, marked_ms, *walk = row
            ns = by_key.get((int(shard), int(org_id), int(ns_id)))
            if ns is None or int(marked_ms) != _ms(ns.mark.ins_time):
                continue
            todo, held, retry = walk or (_WHOLE, [], True)
            todo, held = _ranges(todo), _ranges(held)
        except (TypeError, ValueError):
            continue
        if todo:
            ns.todo, ns.held, ns.retry = todo, held, bool(retry)
    order = sorted(marked, key=lambda ns: ns.key)
    try:
        after = tuple(int(x) for x in pass_context.resume_key("after"))
    except (TypeError, ValueError):
        after = ()
    i = next((i for i, ns in enumerate(order) if ns.key > after), 0)
    # A walk through held steps comes last: read in a pass that the first walks leave
    # behind, it would run every behind interval.
    return sorted(order[i:] + order[:i], key=lambda ns: ns.retry)


def _entry(ns: _Marked) -> list[Any]:
    """A sweep in the cursor: its namespace and mark, then its walk, which a walk through
    held steps over the whole term space leaves out."""
    entry = [*ns.key, _ms(ns.mark.ins_time)]
    if ns.retry and ns.todo == _WHOLE and not ns.held:
        return entry
    return [*entry, ns.todo, ns.held, int(ns.retry)]


def _leave_cursor(order: list[_Marked], last: _Marked | None) -> None:
    """The namespace the pass ended on, which the next pass starts after, and each sweep
    left unfinished. A full cursor drops the walks through held steps first and the
    namespace the pass ended on last; a dropped sweep starts over as a first walk."""
    after = list(last.key) if last is not None else pass_context.resume_key("after")
    unfinished = sorted(
        (ns for ns in order if ns.todo and (ns.todo != _WHOLE or ns.held or ns.retry)),
        key=lambda ns: (ns is not last, ns.retry),
    )
    room = pass_context.MAX_CURSOR - len(json.dumps({"after": after, "sweeps": []}))
    sweeps: list[list[Any]] = []
    for ns in unfinished:
        entry = _entry(ns)
        # The entry and the separator before it.
        room -= len(json.dumps(entry)) + 2
        if room < 0:
            break
        sweeps.append(entry)
    pass_context.set_cursor(json.dumps({"after": after, "sweeps": sweeps}))


def _room() -> float:
    """The seconds the pass can still spend reading: what is left but the settle wait."""
    return pass_context.time_left() - settings.knowledge_content_recount_settle_s


@contextmanager
def _until(deadline: float) -> Iterator[None]:
    """A statement that ends by `deadline` (monotonic); outside a supervised pass, which has
    no deadline, the read class's."""
    left = deadline - time.monotonic()
    if left <= 0:
        raise TimeoutError("the recount step ran out of time")
    if math.isinf(left):
        yield
        return
    with ch.statement_timeout(left):
        yield


@contextmanager
def _at_least_read_class(seconds: float) -> Iterator[None]:
    """A read that grows with the namespace: `seconds` when that is longer than the read
    class's bound, the read class's otherwise, so late in a pass it ends no sooner than it
    would outside one; outside a pass (infinite `seconds`) the read class's."""
    if 0 < ch.class_timeout_s("read") < seconds < math.inf:
        with ch.statement_timeout(seconds):
            yield
    else:
        yield


async def _read(ns: _Marked, step: RecountStep, deadline: float) -> Corrections:
    return await _corrections(ns.client, ns.mark.org_id, ns.mark.ns_id, step, deadline)


async def _corrections(
    c: ch.ContentShardClient, org_id: int, ns_id: int, step: RecountStep, deadline: float
) -> Corrections:
    """A step's corrections: its term range in one statement, and each heavy term's counts
    summed over its document-key slices, less what `term_df` holds of it."""
    heavy = [term for term, _ in step.heavy]
    with _until(deadline):
        rows = await store.recount(c, org_id, ns_id, step.lo, step.hi, heavy)
    out = {(r.term, r.level): (r.chunks, r.postings) for r in rows}
    for term, slices in step.heavy:
        live: dict[int, tuple[int, int]] = {}
        for first, last in key_slices(slices):
            pass_context.check_stop()
            with _until(deadline):
                found = await store.term_slice(c, org_id, ns_id, term, first, last)
            for level, (chunks, postings) in found.items():
                had = live.get(level, (0, 0))
                live[level] = (had[0] + chunks, had[1] + postings)
        with _until(deadline):
            held = await store.heavy_term_df(c, org_id, ns_id, term)
        for level in live.keys() | held.keys():
            want, have = live.get(level, (0, 0)), held.get(level, (0, 0))
            if want != have:
                out[term, level] = (want[0] - have[0], want[1] - have[1])
    return out


def _token(item: _Step, rows: Sequence[TermCount]) -> str:
    """The corrections' deduplication token: the namespace, its mark, the read and the
    corrections, so a retried insert of them adds nothing and a later read's never matches
    it."""
    m = item.ns.mark
    digest = hashlib.sha256(repr(sorted(rows)).encode()).hexdigest()[:32]
    return (
        f"term_df:recount:{m.org_id}:{m.ns_id}:{_ms(m.ins_time)}:{item.began_ms}:"
        f"{item.step.lo}:{digest}"
    )


async def _check(item: _Step, result: Result) -> None:
    """Write the step's corrections, except for keys held by a document whose head changed
    since `began_ms - settle`: its batch may have been in flight during the read. Any such
    change holds the step, since a batch in flight can also cancel a key's drift so that it
    reads as no correction. The check that ends the namespace's sweep clears its mark, so
    the pass times the clear with the check."""
    ns, m = item.ns, item.ns.mark
    since = item.began_ms - round(settings.knowledge_content_recount_settle_s * 1000)
    # Each of the check's reads gets half of what the pass has left: one that overruns it
    # fails this namespace and leaves the pass time for the others.
    with _at_least_read_class(pass_context.time_left() / 2):
        written = await store.written_since(ns.client, m.org_id, m.ns_id, since)
    held: set[tuple[int, int]] = set()
    if written and item.corrections:
        for keys in ch_params.chunks(list(item.corrections)):
            with _at_least_read_class(pass_context.time_left() / 2):
                held |= await store.touched(ns.client, m.org_id, m.ns_id, keys, since)
    rows = [
        TermCount(m.org_id, m.ns_id, term, level, *found)
        for (term, level), found in sorted(item.corrections.items())
        if (term, level) not in held
    ]
    if rows:
        if not await _writable(ns):
            ns.stopped = True
            return
        # Each attempt, a retry's too, starts only under a fresh workers lease: a runner
        # whose lease went stale during the reads above may share this drift with the next
        # runner, and both corrections would add up.
        with ch.checked_attempts(pass_context.check_stop):
            await store.insert_term_counts(ns.client, rows, _token(item, rows))
        result.corrections += len(rows)
    if item.documents is not None:
        ns.counting = False
        if written:
            result.held_counts += 1
        else:
            await _count_documents(ns, item.documents, item.began_ms, result)
            if ns.stopped:
                return
    result.held += len(held)
    if written:
        result.held_steps += 1
    ns.passed(item.step, held=written)
    # Checks run in due order, so every correction of the namespace is in before this.
    if not ns.todo and ns.counted and await _writable(ns):
        # As the corrections: a runner past its lease writes nothing.
        with ch.checked_attempts(pass_context.check_stop):
            await store.clear_mark(ns.client, ns.mark)
        ns.cleared = True
        result.recounted += 1


@dataclass
class _Reads:
    """The pass's reads: the steps waiting for their checks, the longest step read and the
    longest check run so far, and the namespace whose walk the time ran out in, a first walk
    if it ran out in any."""

    pending: deque[_Step]
    longest: float = 0.0
    longest_check: float = 0.0
    cut: _Marked | None = None

    async def finish(self, result: Result) -> None:
        """Check the first step waiting, timing its check when it runs. A check is not run
        when the pass has less time left than the longest so far: its namespace stops, and a
        later pass reads the step again."""
        item = self.pending.popleft()
        ns = item.ns
        if ns.stopped:
            return
        if pass_context.time_left() < self.longest_check:
            ns.stopped = True
            self.cut_at(ns)
            return
        began = time.monotonic()
        try:
            await _check(item, result)
        except Exception as e:  # noqa: BLE001 — one namespace's failure must not stop the others
            ns.stopped = True
            pass_context.note_failure(e, f"content namespace {ns.mark.ns_id}")
        self.longest_check = max(self.longest_check, time.monotonic() - began)

    def cut_at(self, ns: _Marked) -> None:
        """Note that the time ran out in the namespace's walk. The pass is behind when that
        happens in any first walk, so a first walk's cut is kept."""
        if self.cut is None or self.cut.retry:
            self.cut = ns

    async def finish_due(self, result: Result) -> None:
        while self.pending and self.pending[0].due <= time.monotonic():
            await self.finish(result)

    def left(self) -> float:
        """What the pass has left after the settle wait and the checks still to run: those
        of the steps waiting in a namespace that goes on and of the next step, each as long
        as the longest check so far."""
        waiting = sum(1 for item in self.pending if not item.ns.stopped)
        return _room() - (waiting + 1) * self.longest_check

    def has_room(self) -> bool:
        """Whether that covers twice the longest step so far, and never less than twice the
        read class's bound, which a step's statements keep outside a pass."""
        return self.left() > 2 * max(self.longest, ch.class_timeout_s("read"))


async def _sweep(ns: _Marked, reads: _Reads, result: Result) -> bool:
    """Read the steps of the namespace's walk from where it stands while the pass has time
    for them and the checks after them; whether it read one."""
    m = ns.mark
    span = settings.knowledge_content_recount_range_postings
    # The checks due run first: they may leave no time for the plan.
    await reads.finish_due(result)
    if not reads.has_room():
        reads.cut_at(ns)
        return False
    # The plan reads the namespace's whole `term_df` and corpus postings: it gets what a
    # step's reads get, never less than the read class's.
    with _at_least_read_class(reads.left() / 2):
        found = await store.plan(ns.client, m.org_id, m.ns_id, span)
    read = False
    steps = (
        step
        for lo, hi in list(ns.todo)
        for step in recount_steps(found.postings, found.heavy, span, lo, hi)
    )
    for step in steps:
        await reads.finish_due(result)
        if ns.stopped:
            break
        if not reads.has_room():
            reads.cut_at(ns)
            break
        pass_context.check_stop()
        began = time.monotonic()
        deadline = began + reads.left() / 2
        with _until(deadline):
            began_ms = await store.now_ms(ns.client)
        documents = None
        if not (ns.counted or ns.counting):
            with _until(deadline):
                documents = await store.documents(ns.client, m.org_id, m.ns_id)
            ns.counting = True
        corrections = await _read(ns, step, deadline)
        read = True
        reads.longest = max(reads.longest, time.monotonic() - began)
        due = time.monotonic() + settings.knowledge_content_recount_settle_s
        reads.pending.append(_Step(ns, step, corrections, began_ms, due, documents))
    return read


async def recount_now(c: ch.ContentShardClient, org_id: int, ns_id: int, run: str) -> int:
    """Recount one namespace's `term_df` from its live postings at once: every step read
    and its corrections written as soon as read, with no settle and no mark, up to
    `knowledge_content_recount_now_concurrency` steps at a time. Only for a namespace no
    batch writes meanwhile: a restore's, which holds its writer leases. `run` names the
    restore in the corrections' deduplication tokens. The corrections written.

    The steps' terms are disjoint and each statement reads only its own terms' `term_df`
    rows, so a step's corrections do not depend on which others have landed. The first step
    that fails cancels the others and is raised, and no step starts after it. A cancelled
    step's insert may have landed: its token makes a retry of the same rows add nothing."""
    span = settings.knowledge_content_recount_range_postings
    found = await store.plan(c, org_id, ns_id, span)
    steps = iter(recount_steps(found.postings, found.heavy, span, 0, LAST_TERM))

    # Each runner takes its next step once its last is written. Under a semaphore, a failed
    # step's release would start a waiting step before the group cancels it.
    async def take_steps() -> int:
        written = 0
        for step in steps:
            corrections = await _corrections(c, org_id, ns_id, step, math.inf)
            rows = [
                TermCount(org_id, ns_id, term, level, *counts)
                for (term, level), counts in sorted(corrections.items())
            ]
            if rows:
                digest = hashlib.sha256(repr(rows).encode()).hexdigest()[:32]
                token = f"term_df:restore:{run}:{org_id}:{ns_id}:{step.lo}:{digest}"
                await store.insert_term_counts(c, rows, token)
                written += len(rows)
        return written

    try:
        async with asyncio.TaskGroup() as group:
            runners = [
                group.create_task(take_steps())
                for _ in range(settings.knowledge_content_recount_now_concurrency)
            ]
    except ExceptionGroup as failed:
        raise failed.exceptions[0] from None
    return sum(runner.result() for runner in runners)


def _count_token(org_id: int, ns_id: int, metric: str, began_ms: int, delta: int) -> str:
    """A count correction's deduplication token: the namespace, the measure, the read and
    the delta, so a retried insert of it adds nothing and a later read's never matches it."""
    return f"metering:recount:{org_id}:{ns_id}:{metric}:{began_ms}:{delta}"


async def _count_documents(ns: _Marked, found: store.Count, began_ms: int, result: Result) -> None:
    """Bring the namespace's running count of live documents to what its step's read found,
    the step's check having found no head written meanwhile."""
    delta = found.found - found.counted
    if delta:
        if not await _writable(ns):
            ns.stopped = True
            return
        m = ns.mark
        row = metering_store.count_row(m.org_id, m.ns_id, m.org, m.namespace, cm.DOCUMENTS, delta)
        token = _count_token(m.org_id, m.ns_id, cm.DOCUMENTS, began_ms, delta)
        # As the term count corrections: a runner past its lease writes nothing.
        with ch.checked_attempts(pass_context.check_stop):
            await metering_store.insert(ns.client, [row], token)
        result.counted += 1
    ns.counted = True


@dataclass
class _Unembedded:
    """A namespace marked for a count of its chunks without a vector, as read and waiting
    for its check: the delta that brings `metric`'s running count to what its rows hold."""

    client: ch.ContentShardClient
    mark: store.Mark
    placed: content_placement.Placed
    model: str
    metric: str
    delta: int
    # When (the shard's clock, epoch milliseconds) its read began, and when (monotonic) a
    # batch in flight at the read has landed.
    began_ms: int
    due: float


async def _serving(placed: content_placement.Placed) -> str | None:
    """The namespace's one model, None while it changes model: a switch's count of both
    models is its own (`model_switch`)."""
    entry = (await content_directory.resolve(placed.org, [placed.namespace])).placed.get(
        placed.namespace
    )
    return entry.models[0] if entry is not None and len(entry.models) == 1 else None


async def _clear_unembedded(c: ch.ContentShardClient, mark: store.Mark) -> None:
    # As the corrections: a runner past its lease writes nothing.
    with ch.checked_attempts(pass_context.check_stop):
        await store.clear_mark(c, mark, store.UNEMBEDDED)


async def _read_unembedded(
    c: ch.ContentShardClient,
    mark: store.Mark,
    placed: content_placement.Placed,
    result: Result,
) -> _Unembedded | None:
    """The marked namespace's count to correct, once its settle wait has passed; None when
    it has none. A count of 0 is left as it is and one that is right clears the mark; one
    with chunks queued keeps it, since a drain batch may be landing their vectors, and so
    does a namespace changing model."""
    model = await _serving(placed)
    if model is None:
        return None
    metric = unembedded_metric(model)
    o, n = mark.org_id, mark.ns_id
    counted, queued = await store.unembedded_state(c, o, n, model, metric)
    if counted and not queued:
        with _at_least_read_class(_room() / 2):
            count = await store.unembedded(c, o, n, model, metric)
        if count.queued:
            queued = True
        elif count.found != count.counted:
            due = time.monotonic() + settings.knowledge_content_recount_settle_s
            delta = count.found - count.counted
            return _Unembedded(c, mark, placed, model, metric, delta, count.at_ms, due)
    if queued:
        result.held_counts += 1
    else:
        await _clear_unembedded(c, mark)
    return None


async def _unembedded_marks(
    shard: int, refused: Collection[str], result: Result
) -> tuple[int, list[_Unembedded]]:
    """How many namespaces of the shard are marked for a count of their chunks without a
    vector, and the counts to correct of those `active` namespaces of orgs that take work,
    each read while the pass has time left for its settle wait (`_read_unembedded`)."""
    c = await content_directory.writer_client(shard)
    found = [
        m for m in await store.marks(c, store.UNEMBEDDED) if org_registry.takes_work(m.org, refused)
    ]
    out: list[_Unembedded] = []
    for org_id in sorted({m.org_id for m in found}):
        mine = [m for m in found if m.org_id == org_id]
        placed = await content_placement.rows(c, org_id, [m.ns_id for m in mine])
        for m in mine:
            row = placed.get(m.ns_id)
            if row is None or row.state != "active":
                continue
            if _room() <= 0:
                return len(found), out
            pass_context.check_stop()
            try:
                item = await _read_unembedded(c, m, row, result)
            except Exception as e:  # noqa: BLE001 — one namespace's failure leaves the others read
                pass_context.note_failure(e, f"content namespace {m.ns_id}")
                continue
            if item is not None:
                out.append(item)
    return len(found), out


async def _check_unembedded(item: _Unembedded, result: Result) -> None:
    """Insert the count's correction and clear its mark, unless a head of its namespace was
    written since its read began less the settle wait, as a step's check holds its
    corrections, which keeps the mark; nothing when the namespace may no longer be written
    or now changes model."""
    p = item.placed
    since = item.began_ms - round(settings.knowledge_content_recount_settle_s * 1000)
    with _at_least_read_class(pass_context.time_left() / 2):
        written = await store.written_since(item.client, p.org_id, p.ns_id, since)
    if written:
        result.held_counts += 1
        return
    if not await _writable_at(item.client, p.org, p.org_id, p.ns_id, p.generation):
        return
    if await _serving(p) != item.model:
        return
    row = metering_store.count_row(p.org_id, p.ns_id, p.org, p.namespace, item.metric, item.delta)
    token = _count_token(p.org_id, p.ns_id, item.metric, item.began_ms, item.delta)
    with ch.checked_attempts(pass_context.check_stop):
        await metering_store.insert(item.client, [row], token)
    result.counted += 1
    await _clear_unembedded(item.client, item.mark)


async def _count_unembedded(shards: Sequence[int], refused: Collection[str], result: Result) -> int:
    """Correct the counts of chunks without a vector of the namespaces marked for them on
    `shards`, in the time the pass has left: each read, then each checked after its settle
    wait. How many namespaces were marked for one."""
    counts: list[_Unembedded] = []
    marked = 0
    for shard in shards:
        if _room() <= 0:
            break
        pass_context.check_stop()
        try:
            n, found = await _unembedded_marks(shard, refused, result)
        except Exception as e:  # noqa: BLE001 — one unreachable shard must not stop the others
            pass_context.note_failure(e, f"content shard {shard}")
            continue
        marked += n
        counts += found
    for item in counts:
        wait = item.due - time.monotonic()
        if wait > 0:
            await asyncio.sleep(wait)
        pass_context.check_stop()
        try:
            await _check_unembedded(item, result)
        except Exception as e:  # noqa: BLE001 — one namespace's failure must not stop the others
            pass_context.note_failure(e, f"content namespace {item.placed.ns_id}")
    return marked


async def marked_anywhere(shard_bound_s: float) -> bool:
    """Whether a serving shard holds a mark of an org that takes work, for the recount or
    for the count of chunks without a vector, read on each shard's writer service as
    `recount` reads them: every shard side by side, each for at most `shard_bound_s`. A
    shard that does not answer in that time, or raises, is skipped with a warning, so it
    hides no other shard's mark. False while this process may pick no org
    (`work_refused`)."""
    refused = await org_registry.work_refused()
    if refused is None:
        return False
    shards = await content_directory.serving_shards()
    found = await asyncio.gather(*(_shard_marked(s, refused, shard_bound_s) for s in shards))
    return any(found)


async def _shard_marked(shard: int, refused: Collection[str], shard_bound_s: float) -> bool:
    """Whether `shard` holds a mark of an org that takes work, read for at most
    `shard_bound_s`, connect, both reads and a reconnect included; False, with a warning,
    when it raises or does not answer in time."""
    try:
        async with asyncio.timeout(shard_bound_s):
            c = await content_directory.writer_client(shard)
            for pass_name in (store.RECOUNT, store.UNEMBEDDED):
                marks = await store.marks(c, pass_name)
                if any(org_registry.takes_work(m.org, refused) for m in marks):
                    return True
    except Exception as e:  # noqa: BLE001 — a shard that does not answer must not hide the rest
        # Its marks wait for the next pass, which notes the shard if it still fails.
        log.warning("content_recount: shard %s did not answer the start check: %r", shard, e)
    return False


async def recount(shards: Sequence[int] | None = None) -> Result:
    """One pass over `shards`, every content shard no restore replaced by default."""
    result = Result()
    refused = await org_registry.work_refused()
    if refused is None:
        return result
    if shards is None:
        shards = await content_directory.serving_shards()
    marked: list[_Marked] = []
    for shard in shards:
        pass_context.check_stop()
        try:
            # On the writer service: the pass writes the corrections its reads decide, and
            # its whole-range reads stay out of the search service's cache.
            marked += await _marked(shard, await content_directory.writer_client(shard), refused)
        except Exception as e:  # noqa: BLE001 — one unreachable shard must not stop the others
            pass_context.note_failure(e, f"content shard {shard}")
    if not marked:
        if not await _count_unembedded(shards, refused, result):
            pass_context.mark_idle()
        return result
    order = _resume(marked)
    reads = _Reads(deque())
    last: _Marked | None = None
    for ns in order:
        if reads.cut is not None:
            break
        try:
            if await _sweep(ns, reads, result):
                last = ns
        except Exception as e:  # noqa: BLE001 — one namespace's failure must not stop the others
            # The steps it read are still checked; its sweep stops at the one that failed.
            last = ns
            pass_context.note_failure(e, f"content namespace {ns.mark.ns_id}")
        _leave_cursor(order, last)
    if reads.cut is order[0] and not reads.longest:
        # A pass with no time for its first namespace's first step reads nothing, and so
        # will the next ones unless a setting changes: noted, so that it shows.
        pass_context.note_failure(
            TimeoutError("a step needs twice ch_timeout_read_s left after the settle wait"),
            "content recount pass",
        )
    while reads.pending:
        await asyncio.sleep(max(reads.pending[0].due - time.monotonic(), 0.0))
        pass_context.check_stop()
        await reads.finish(result)
        _leave_cursor(order, last)
    _leave_cursor(order, last)
    result.oldest_mark_s = max((ns.mark.age_s for ns in order if not ns.cleared), default=0)
    # Once every step's check, and the marks it clears, are in: the counts take what the
    # pass has left.
    await _count_unembedded(shards, refused, result)
    # Behind only when the time ran out in a first walk. A walk through held steps is not
    # behind, since under steady writes a sooner read would hold its steps again. A failed
    # namespace or shard does not cancel the behind wait of a pass that moved a walk; a pass
    # that moved none, as when every read or every insert failed, waits the partial retry.
    if reads.cut is not None and not reads.cut.retry:
        pass_context.mark_behind(despite_failures=any(ns.moved for ns in order))
    return result


__all__ = ["Result", "marked_anywhere", "recount", "recount_now"]

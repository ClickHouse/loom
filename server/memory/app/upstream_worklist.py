"""The worklist's `upstream_changed` kind and the count `memory.health` reports: the rows
that rest on a memory that changed after they were written or last confirmed
(`server.memory.domain.upstream`), found by a walk over the namespace's counted edges;
and the counted edges of live memories into one key, which `memory.backlinks` counts.

`evaluate` walks the edges in windows of at most `SCAN_ROWS` edge rows, in key order from
the namespace's first key, each read with where it ends (`operator_edges.edge_window`). Of
the upstream keys a window's edges point at, it keeps those whose rows changed state after
the first edge into them (`changed_upstreams`, at most `SCAN_UPSTREAMS` a window, newest
first), and, in a namespace that holds kind rows (`holds_state_rows`, read once a walk),
those whose refuted or set-aside state began after it or before an edge into them was
declared, or ended after it; it judges the rows resting on them `BATCH` keys at a time
with the reads every upstream note makes (`upstream.edge_notes`), inside the reader's
scope on both sides. A decision restored since it was set aside holds no `set-aside:` tag
for the prefilter to find it by, so the `reinstated` notes of rows resting on it show on
reads only. Given an upstream key it reads only the edges into that key. The walk stops
at the namespace's end, at its slice or, counting, at `COUNT_STOP` notes; one that
stopped early, or whose prefilter filled, is `capped`, and its counts are floors. A row
whose history cannot be read whole is neither listed nor counted, and the answer's
`degraded` names it. Where a row may be hidden from the reader, each edge read takes only
the edges out of a key that holds a live row the reader reads inside its scope
(`operator_edges._served_only`), and a window, read in one statement, ends past
`SCAN_ROWS` of those: a row hidden from the reader neither makes the walk run, nor fills a
window's prefilter, nor dates an upstream's change, nor adds a statement to the walk, nor
turns `memory.health`'s `upstream_edges` true. That is every
namespace of an org that has stored a label set or holds a removal entry
(`label_scope.may_hold_labelled_rows` answers per org). A read scope narrowed below the
namespace that a caller passes is judged too, though neither `memory.health` nor
`namespace.worklist` serves a token bound below the namespace today. Elsewhere every
counted edge counts, one out of a key no live row holds too.
A namespace with no edge the walk takes answers after one statement (`any_counted_edge`),
sent within what is left of the op's budget less the margin the reads after it keep
(`_check_bound`); the walk's slice is taken from what that statement leaves, and
`memory.health` starts no walk after one that took the whole slice.

The lister reads with sequential consistency, so a list read after a settle answered shows
it settled on any replica. Its count reads plainly, unless the caller already reads with
sequential consistency (`namespace.worklist`'s `fresh`), whose scope it keeps; the count
`memory.health` reports reads plainly. Nothing is kept: every call reads again. Under the
Postgres authority the prefilter reads ClickHouse's history, so a change the projection
has not delivered yet is found by a read after it lands, and the edge reads judge
ClickHouse's rows, so a row whose head took a removal or moved into the shadow there still
counts until its revision lands.
"""

from __future__ import annotations

import asyncio
import math
import time
from collections.abc import Callable, Sequence
from contextlib import AbstractContextManager, nullcontext
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Final, Literal, NamedTuple

from server.core.ch import (
    plain_reads,
    sequential_reads,
    sequential_reads_active,
    statement_timeout,
    stops_when_cut,
)
from server.core.ch_errors import TIMEOUT_EXCEEDED_CODE, error_code
from server.core.datetimes import to_naive_utc
from server.core.errors import BackendTimeoutError
from server.core.repo_base import _CHClient
from server.identity.app.request_scope import request_scope
from server.identity.domain.read_scope import ReadFilters
from server.memory.app import upstream
from server.memory.domain.memory_types import KIND_TYPES
from server.memory.domain.upstream import Change, Edge, Note, counted, first_declared, keep_args
from server.memory.domain.worklist import UPSTREAM_CHANGED, Caller, Entry
from server.memory.store import operator_edges, upstream_reads
from server.observability import degradations
from server.observability.budgets import request_time_left_s

# not a setting: the edge rows one window spans
SCAN_ROWS: Final = 100_000
# not a setting: the changed upstream keys one window evaluates
SCAN_UPSTREAMS: Final = 2_000
# not a setting: the upstream keys one evaluation round reads
BATCH: Final = 200
# not a setting: the lister's longest slice, inside namespace.worklist's 3 s budget
SLICE_S: Final = 2.5
# not a setting: what the slice leaves of that budget for the kinds read after it
MARGIN_S: Final = 0.3
# not a setting: the notes a count stops at
COUNT_STOP: Final = 1_000
# not a setting: the longest memory.health's count runs, a share of the op's budget
HEALTH_SLICE_S: Final = 0.120
# not a setting: what that count leaves of the op's budget
HEALTH_MARGIN_S: Final = 0.020

Mode = Literal["list", "count"]


class Flagged(NamedTuple):
    """One note: the dependent row, its note on one edge, and, when listed, per edge the
    other writers' live rows at its key with an open note (`RowNotes.others`)."""

    row: upstream.RowRef
    note: Note
    others: dict[tuple[str, str], int]


@dataclass(frozen=True, slots=True)
class Evaluation:
    """What one walk found, and whether it stopped short of the whole namespace."""

    flagged: list[Flagged]
    capped: bool

    @property
    def groups(self) -> int:
        """The upstream keys with an open note."""
        return len({f.note.edge.to_key for f in self.flagged})


def out_of_time(e: BaseException) -> bool:
    """The walk's slice ended: its own deadline, the client's or ClickHouse's."""
    return isinstance(e, TimeoutError | BackendTimeoutError) or (
        error_code(e) == TIMEOUT_EXCEEDED_CODE
    )


def reads(mode: Mode) -> AbstractContextManager[None]:
    """A list reads with sequential consistency. A count reads plainly, inside a caller's
    sequential scope as that scope reads: a count asked right after a settle holds it."""
    if mode == "list":
        return sequential_reads()
    return nullcontext() if sequential_reads_active() else plain_reads()


async def evaluate(
    org: str,
    namespace: str,
    *,
    scope: ReadFilters,
    slice_s: float,
    mode: Mode,
    op: str,
    upstream_key: str | None = None,
) -> Evaluation:
    """The notes of the namespace's rows inside `scope`, or of the rows resting on
    `upstream_key`, found within `slice_s` seconds; `op` names the read in `degraded`. A
    read that fails raises."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + slice_s

    def left() -> float:
        if (s := deadline - loop.time()) <= 0:
            raise TimeoutError
        return s

    flagged: list[Flagged] = []
    progress = upstream.Progress()
    capped = False
    try:
        with reads(mode), stops_when_cut():
            async with asyncio.timeout(slice_s):
                capped = await _walk(
                    org, namespace, scope, mode, upstream_key, left, flagged, progress
                )
    except Exception as e:
        if not out_of_time(e):
            raise
        capped = True
    if progress.unknown_reason:
        degradations.partial(op, "upstream_unavailable", progress.unknown_reason)
    return Evaluation(flagged, capped)


async def _walk(
    org: str,
    namespace: str,
    scope: ReadFilters,
    mode: Mode,
    upstream_key: str | None,
    left: Callable[[], float],
    flagged: list[Flagged],
    progress: upstream.Progress,
) -> bool:
    """Add the notes of each window to `flagged`, one window after another; whether a
    prefilter filled or the count stopped, so the walk saw less than every note."""
    # A namespace without kind rows has no refuted or set-aside upstream to look for: read
    # beside the first window's edges, so the walk's slice does not wait for it.
    with statement_timeout(left()):
        gate = asyncio.ensure_future(upstream_reads.holds_state_rows(org, namespace, scope=scope))
    try:
        capped = False
        after: str | None = ""
        while after is not None:
            if upstream_key is None:
                with statement_timeout(left()):
                    edges, end = await operator_edges.edge_window(
                        org, namespace, after=after, rows=SCAN_ROWS, scope=scope
                    )
            else:
                end = None
                with statement_timeout(left()):
                    edges = [
                        e
                        for e in await operator_edges.edges_into(
                            org, namespace, [upstream_key], scope=scope
                        )
                        if counted(e)
                    ]
            into: dict[str, list[Edge]] = {}
            for e in edges:
                into.setdefault(e.to_key, []).append(e)
            since = {key: min(e.written_at for e in es) for key, es in into.items()}
            # The latest declaration no later write re-affirmed: an edge before which a state
            # run began raises its note whatever its write time.
            declared = {
                key: max(times)
                for key, es in into.items()
                if (times := [d for e in es if (d := first_declared(e)) is not None])
            }
            with statement_timeout(left()):
                changed = await upstream_reads.changed_upstreams(
                    org,
                    namespace,
                    since,
                    scope=scope,
                    limit=SCAN_UPSTREAMS,
                    states=bool(since) and await gate,
                    declared=declared,
                )
            capped |= len(changed) >= SCAN_UPSTREAMS
            keys = [key for key, _ in changed]
            for start in range(0, len(keys), BATCH):
                batch = [e for key in keys[start : start + BATCH] for e in into[key]]
                with statement_timeout(left()):
                    # A count prints no entry, so it does not count other writers' rows.
                    found = await upstream.edge_notes(
                        org, namespace, batch, scope, progress, with_others=mode == "list"
                    )
                flagged += [
                    Flagged(ref, note, dict(notes.others))
                    for ref, notes in found.items()
                    for note in notes.notes
                ]
                if mode == "count" and len(flagged) >= COUNT_STOP:
                    return True
            after = end
        return capped
    finally:
        gate.cancel()
        await asyncio.gather(gate, return_exceptions=True)


def _newest(f: Flagged) -> Change:
    return max(f.note.changes, key=lambda c: c.changed_at)


def _spread(flagged: Sequence[Flagged], limit: int) -> list[Entry]:
    """At most `limit` entries, spread across the upstream keys: the keys by their newest
    change, newest first, then by key; each key gives one entry, then a second each, and
    so on. A key's entries come together, by the upstream version their row stood behind,
    then by memory key."""
    groups: dict[str, list[Flagged]] = {}
    for f in flagged:
        groups.setdefault(f.note.edge.to_key, []).append(f)
    order = sorted(
        groups, key=lambda k: (-max(_newest(f).changed_at for f in groups[k]).timestamp(), k)
    )
    for key in order:
        groups[key].sort(
            key=lambda f: ((t.version if (t := _newest(f).then) else 0), f.row.memory_key)
        )
    ranked = [
        (turn, rank, f) for rank, key in enumerate(order) for turn, f in enumerate(groups[key])
    ]
    taken = sorted(ranked, key=lambda r: (r[0], r[1]))[:limit]
    taken.sort(key=lambda r: (r[1], r[0]))
    return [_entry(f, len(groups[f.note.edge.to_key])) for _, _, f in taken]


def _entry(f: Flagged, flagged_in_group: int) -> Entry:
    """The entry of one note: the dependent row as its target, the edge's newest change
    as its `upstream`, with the call that keeps the row resting on the edge, and the row's
    kind and its own refuted or set-aside state."""
    change = _newest(f)
    call = upstream.keep_call(keep_args(f.row.namespace, f.note))
    dependent = f.note.dependent
    return Entry(
        kind=UPSTREAM_CHANGED,
        target_kind="memory",
        target_key=f.row.memory_key,
        agent=f.row.agent,
        ref=f.note.dependent.memory_id,
        revision=None,
        state=change.kind,
        label=f.row.memory_key,
        waiting_since=to_naive_utc(change.changed_at),
        user_id=f.row.user_id,
        session_id=f.row.session_id,
        upstream=upstream.change_entry(f.note, change, f.others, call).model_dump(),
        # A row revised and refuted holds two changes on the note.
        upstream_changed_rows=len({c.row.memory_id for c in f.note.changes}),
        upstream_dependents_flagged=flagged_in_group,
        dependent_kind=dependent.memory_type if dependent.memory_type in KIND_TYPES else None,
        dependent_state=dependent.state or None,
    )


class UpstreamRead(tuple[int, bool, list[Entry]]):
    """The kind's answer with the changed upstream keys it counted (`Counted.groups`)."""

    groups: int


async def list_upstream_changed(
    org: str, namespace: str, limit: int, caller: Caller, *, upstream_key: str | None = None
) -> UpstreamRead:
    """The notes of the namespace's rows, each an entry, spread across the upstream keys:
    their count, whether the walk was capped, and at most `limit` entries; a `limit` of 0
    counts only, reading plainly unless the caller reads sequentially. The walk runs for
    what is left of the op's budget, at most `SLICE_S`. `also_settles_other_writers` counts
    the rows the caller did not write, so the read is the caller's own."""
    mode: Mode = "list" if limit else "count"
    found = Evaluation([], False)
    scope = request_scope()
    if upstream_key is not None or await _holds_counted_edge(org, namespace, scope, mode):
        found = await evaluate(
            org,
            namespace,
            scope=scope,
            slice_s=min(SLICE_S, request_time_left_s("namespace.worklist") - MARGIN_S),
            mode=mode,
            op="namespace.worklist",
            upstream_key=upstream_key,
        )
    answer = UpstreamRead((len(found.flagged), found.capped, _spread(found.flagged, limit)))
    answer.groups = found.groups
    return answer


async def _holds_counted_edge(org: str, namespace: str, scope: ReadFilters, mode: Mode) -> bool:
    """Whether the namespace may hold a counted edge out of a key that holds a live row the
    request reads inside `scope`, read as the walk reads: a false is exact, so the walk is
    skipped. It runs inside what the walk's slice is taken from (`_check_bound`), so a cut
    raises and the kind answers as unavailable."""
    with reads(mode), _check_bound("namespace.worklist", MARGIN_S):
        return await operator_edges.any_counted_edge(org, namespace, scope=scope)


def _check_bound(op: str, margin: float) -> AbstractContextManager[None]:
    """The bound of the counted-edge check: what is left of `op`'s budget less `margin`,
    which the reads after it keep, so the check and the walk after it end inside the
    budget. With nothing left it raises `TimeoutError` before any statement is sent; with
    no request bound (a worker pass) the statement takes its class bound."""
    left = request_time_left_s(op) - margin
    if left <= 0:
        raise TimeoutError
    return statement_timeout(left) if math.isfinite(left) else nullcontext()


class UpstreamCount(NamedTuple):
    """`memory.health`'s count: the notes (None when the count failed), whether that is a
    floor, and whether the namespace may hold a counted edge (None when that read failed
    or was cut)."""

    flagged: int | None
    lower_bound: bool
    edges: bool | None


async def count_upstream_flagged(org: str, namespace: str, *, scope: ReadFilters) -> UpstreamCount:
    """The notes of the namespace's rows inside `scope`, read plainly: 0 after one
    statement where the namespace holds no edge the walk takes (`any_counted_edge`), else
    a count bounded by what is left of `memory.health`'s budget, at most `HEALTH_SLICE_S`,
    and a floor when cut. That statement runs within what is left of the budget less
    `HEALTH_MARGIN_S`, and one cut answers as one that failed. A check that took the whole
    slice answers the floor without starting the walk."""
    started = time.monotonic()
    try:
        with plain_reads(), _check_bound("memory.health", HEALTH_MARGIN_S):
            edges = await operator_edges.any_counted_edge(org, namespace, scope=scope)
    except Exception as e:  # noqa: BLE001 — the count is one part of the report, a cut check too
        degradations.partial("memory.health", "upstream_unavailable", type(e).__name__)
        return UpstreamCount(None, False, None)
    if not edges:
        return UpstreamCount(0, False, False)
    slice_s = min(HEALTH_SLICE_S, request_time_left_s("memory.health") - HEALTH_MARGIN_S)
    # Where a row may be hidden, the walk's first window repeats the check's scan of the
    # namespace's rows for the served keys, so a check that took the slice leaves a walk
    # cut before that window answers. Elsewhere the check is one read of the edges that
    # stops at the first counted one, usually 10 to 17 ms: one that took the slice means
    # statements answer slowly, and the first window sends at least two in sequence (its
    # bound, then its edges), so it would not answer inside the slice either.
    if time.monotonic() - started >= slice_s:
        return UpstreamCount(0, True, True)
    try:
        found = await evaluate(
            org, namespace, scope=scope, slice_s=slice_s, mode="count", op="memory.health"
        )
    except Exception as e:  # noqa: BLE001 — the count is one part of the report
        degradations.partial("memory.health", "upstream_unavailable", type(e).__name__)
        return UpstreamCount(None, False, True)
    return UpstreamCount(len(found.flagged), found.capped, True)


async def dependents_total(
    org: str, namespace: str, key: str, *, scope: ReadFilters, ch: _CHClient | None = None
) -> int:
    """The counted edges into `key` whose `from_key` holds a live row inside `scope`: the
    edges into the key, read through `ch` (`counted_edges_into`), then the versions at
    their source keys (`held_dependents`)."""
    edges = await counted_edges_into(org, namespace, key, ch=ch)
    return await held_dependents(org, namespace, edges, scope=scope)


async def counted_edges_into(
    org: str, namespace: str, key: str, *, ch: _CHClient | None = None
) -> list[Edge]:
    """The counted edges into `key`, read through `ch`, whatever holds their source keys."""
    return [e for e in await operator_edges.edges_into(org, namespace, [key], ch=ch) if counted(e)]


async def held_dependents(
    org: str, namespace: str, edges: Sequence[Edge], *, scope: ReadFilters
) -> int:
    """How many of `edges` come out of a key that holds a live row inside `scope`: the
    versions at their source keys, with no kind state, which whether a row is live does
    not read. No edges, no read."""
    if not edges:
        return 0
    ladder = await upstream_reads.ladder_versions(
        org, namespace, sorted({e.from_key for e in edges}), scope=scope, states=False
    )
    held = upstream.held_keys(ladder.versions, datetime.now(UTC))
    return sum(e.from_key in held for e in edges)

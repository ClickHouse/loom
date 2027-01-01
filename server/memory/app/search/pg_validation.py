"""Search under the Postgres authority: ClickHouse ranks, Postgres says what is current.

A read at the barrier (`admit`: every revision through each namespace's generation is in
ClickHouse, or 503 PROJECTION_BEHIND) waits for what is owed; one made for a caller waits,
in a name whose rows the caller's label scope may leave out, for the revisions it reads
alone (`admit_readable`). A `memory.search` reads from Postgres instead the gap of each
namespace its caller reads whole (`server.memory.app.search.overlay`) and waits here only
for the markers its overlay does not stand for (`admit_seen`); for a namespace past the
overlay's cap that holds an owed delivery, at its barrier (`admit_seen`) or, under a read
scope narrowed to a user or a session, by the revisions the caller reads
(`admit_readable`); and, in a namespace whose rows the caller's scope may leave out, which
it does not overlay, for the revisions the caller reads (`admit_readable`). Each memory
hit is served only while the head of its own key still shows what its document was built
from (`validate`, `stale_flags`); a page is refilled once from the ranked remainder and
counts what it dropped (`stale_dropped`). A hit whose key's head the caller's label scope
leaves out answers as one of a key with no head, as a read by key answers it: it is
dropped and counted nowhere, and a page reads on for its place only as private work.
What is checked and what is not: docs/architecture/storage-authority.md, "Search".
"""

from __future__ import annotations

import asyncio
import enum
import time
from collections.abc import AsyncIterator, Awaitable, Callable, Coroutine, Iterable, Sequence
from contextlib import asynccontextmanager, nullcontext
from contextvars import ContextVar
from typing import TYPE_CHECKING, Any, NamedTuple

from server.auth import namespace_labels
from server.core import label_scope, naming, pg, unconfirmed
from server.core.ch import op_named, sequential_reads
from server.core.diagnostics import private_work
from server.core.hashing import hash_text
from server.identity.domain.read_scope import WHOLE_NAMESPACE, ReadFilters
from server.knowledge.app import coverage_tally
from server.memory.app import provenance
from server.memory.app.pg_admission import (
    ProjectionBehindError,
    wait_confirmed,
    wait_kept,
    wait_searchable,
)
from server.memory.app.search.knobs import fill_places
from server.memory.app.search.scoring import rows_per_key
from server.memory.app.search.telemetry import record_page
from server.memory.app.set_chunks import set_chunk_identities
from server.memory.domain.context_block import is_named_match, without_held_values
from server.memory.domain.provenance import fenced_class
from server.memory.domain.redaction_lineage import is_content_hash
from server.memory.domain.search_types import hit_row, hit_row_key, is_replaced, is_shared_row
from server.memory.domain.trust import attests
from server.memory.store import pg_memory
from server.observability import degradations, pg_pipeline
from server.settings import settings

if TYPE_CHECKING:
    from server.core.label_scope import LabelScope
    from server.memory.api.models_search import _MemorySearchHit
    from server.memory.app.search.context import SearchContext, StaleVersions


async def admit(
    org: str,
    namespaces: Sequence[str] | None,
    cap_s: float | None = None,
    owed: int = pg_memory.SEARCHED,
    *,
    parked: pg_memory.Parked | None = None,
    deadline: float | None = None,
    scope: LabelScope | None = None,
) -> bool:
    """Whether the rest of the read goes sequentially, which the barrier's one statement
    decides: a revision of these namespaces (all the org's when None) still owes ClickHouse one
    of the `owed` targets, or, on a replicated ClickHouse, one of them holds an unconfirmed
    marker (`server.core.unconfirmed`): the statement captures the newest. What is owed is
    waited for first, no longer than LOOM_PG_PROJECTION_WAIT_MS (and `cap_s`, the caller's time
    left). A cap spent before the wait starts, 0 included, only checks what is owed: the wait
    publishes no delivery past its deadline (`deliver_namespace`), so it fails at once on any
    revision ClickHouse lacks. A wait is recorded in `loom.pg.search_wait_ms` under the op the
    request invoked. A marker on SharedMergeTree makes the read sequential, which sees every
    acknowledged insert; on self-managed replicas the wait confirms the markers up to it, and
    those its own publication of what is owed leaves (`wait_confirmed`). With `parked` (a
    search's), the statement also looks for a parked delivery of these namespaces owing one of
    `owed` (`pg_memory.Parked`): nothing waits for it, so the search reads without its rows and
    its answer names `memory.search: writes_parked` in `degraded`. A delivery waited for can
    park during the wait, which then ends without it, so the namespaces waited for are probed
    again. A wait no request waits on, or one of several waits that share one budget, passes
    its own `deadline` (monotonic) in place of LOOM_PG_PROJECTION_WAIT_MS and `cap_s`.

    `scope` is the request's label scope of what the read serves, for a read made for a
    caller: a name whose rows it may leave out (`LabelScope.leaves_out`: a derived shadow,
    and the namespace itself where a removal entry the caller does not hold lapsed) waits
    for the revisions the scope admits alone (`admit_readable`), on the deadline the names
    it reads whole wait on, so below `pg_memory.UNPUBLISHED_MAX` (`admit_readable`) neither
    the wait, its 503, the read's consistency nor its `writes_parked` depends on a revision
    the caller does not read. The read also serves the rows of each named target's derived
    shadow that the scope reads a label set of, where a labelled write is stored: such a
    shadow it does not list waits for its caller's own revisions alone (`admit_own`), so a
    read right after the caller's labelled write reads it, and neither that wait nor what it
    costs turns on another writer's revision. Without a scope every revision is waited for:
    what a read for no caller, or a write that decides over every row, takes. Every
    namespace of the org (`namespaces` None) waits at the barrier under any scope."""
    if not pg.enabled():
        return False
    split = split_by_scope(namespaces, scope)
    if scope is None or (not split.apart and not split.own):
        return await _admit_whole(org, split.whole, cap_s, owed, parked=parked, deadline=deadline)
    deadline = wait_deadline(deadline, cap_s)
    sequential = False
    if split.whole:
        sequential = await _admit_whole(
            org, split.whole, cap_s, owed, parked=parked, deadline=deadline
        )
    readable = await admit_readable(
        org, split.apart, owed=owed, scope=scope, deadline=deadline, parked=parked
    )
    own = await admit_own(org, split.own, owed=owed, deadline=deadline, parked=parked)
    return readable or own or sequential


async def _admit_whole(
    org: str,
    namespaces: Sequence[str] | None,
    cap_s: float | None,
    owed: int,
    *,
    parked: pg_memory.Parked | None,
    deadline: float | None,
) -> bool:
    """`admit` over every revision of `namespaces`, at their barrier."""
    listing = await unconfirmed.listing()
    seen = await pg_memory.barrier(org, namespaces, owed, parked=parked, marked=listing is not None)
    if seen.parked:
        note_parked()
    return await admit_seen(
        org, namespaces, seen, listing, cap_s, owed, parked=parked, deadline=deadline
    )


async def caller_scope(org: str, namespaces: Sequence[str]) -> LabelScope | None:
    """The current request's label scope over the targets of `namespaces`, what a wait a
    read makes for its caller follows (`admit`'s `scope`), loaded as one that serves no row
    (`label_scope.unnoted_scope`): the wait notes no shadow on the reply and no platform
    grant on the call's audit rows, which stay those of the reads that serve rows; a gate
    check the load makes still notes the audience's cut. None without the Postgres
    authority, where nothing waits, so no scope is loaded for it."""
    if not pg.enabled():
        return None
    return await label_scope.unnoted_scope(org, sorted({naming.target_of(n) for n in namespaces}))


class _Split(NamedTuple):
    """The names of a wait as `split_by_scope` splits them."""

    whole: Sequence[str] | None
    apart: list[str]
    own: Sequence[str]


def split_by_scope(namespaces: Sequence[str] | None, scope: LabelScope | None) -> _Split:
    """`namespaces` (every namespace of the org when None) as a wait under `scope` takes
    them: those it reads whole, waited for at their barrier; those whose rows it may leave
    out, waited for by the revisions it admits (`admit_readable`); and the derived shadow of
    each named target that the scope reads a label set of on loom.memory
    (`label_scope.reads_shadows`) and the read does not list, whose rows the read serves and
    where its caller's labelled write is stored, waited for by the caller's own revisions
    alone (`admit_own`). Without a scope, and for every namespace of the org under one,
    every name waits at its barrier. The split depends on the caller's scope alone."""
    if scope is None or namespaces is None:
        return _Split(namespaces, [], [])
    apart = [n for n in namespaces if scope.leaves_out(n)]
    targets = [n for n in namespaces if not naming.is_shadow(n)]
    shadows = label_scope.reads_shadows(scope, targets, table="loom.memory")
    return _Split(
        [n for n in namespaces if n not in apart],
        apart,
        [s for s in shadows if s not in namespaces],
    )


def wait_deadline(deadline: float | None, cap_s: float | None) -> float:
    """The monotonic instant a wait ends: `deadline` when given, else
    LOOM_PG_PROJECTION_WAIT_MS from now, no later than `cap_s` from now."""
    if deadline is not None:
        return deadline
    wait_s = settings.pg_projection_wait_ms / 1000
    return time.monotonic() + (wait_s if cap_s is None else min(wait_s, cap_s))


async def admit_readable(
    org: str,
    namespaces: Sequence[str],
    *,
    owed: int,
    scope: LabelScope,
    deadline: float,
    parked: pg_memory.Parked | None = None,
    published_history: bool = False,
    marked: bool = False,
    read: ReadFilters = WHOLE_NAMESPACE,
) -> bool:
    """`admit`'s wait over the revisions of `namespaces` whose journal rows `scope` admits
    alone, and that lie inside the read scope `read` (the search overlay passes its
    caller's, which may narrow them to a user or a session), for a read that serves its
    caller what it reads of names holding rows it may not read, and whether the rest of the
    read goes sequentially: one of them still owed, or on a replicated ClickHouse holding a
    marker. An owed delivery of a revision it leaves out is not waited for, and on
    self-managed replicas only the delivery markers of the revisions it keeps, those their
    publication leaves included, are confirmed (`wait_kept`); with `marked` the markers are
    read without a replicated ClickHouse too, and one makes the read sequential. A revision
    whose journal row is not found is kept. A probe that stops at the first row of each name
    (`pg_memory.unpublished_any`) finds whether there is anything to judge, and only then
    does the read that judges them run (`pg_memory.unpublished`). That read takes at most
    `pg_memory.UNPUBLISHED_MAX` rows of each name, whoever reads them: a name holding more
    owed deliveries or markers is read again until the deadline, so past it the read answers
    503 for a backlog of that size, as a wait for every revision did, and one holding more
    parked deliveries holds a parked one it keeps, which no retry changes. The wait runs
    until `deadline` (monotonic), moved on by the time those reads take, so they are not
    taken from it, and fails closed: 503 PROJECTION_BEHIND past it while one it keeps is
    owed or unconfirmed. With `parked`, a parked delivery of a revision it keeps, found by
    that read or parked while the wait ran (of the kind `parked` names), names
    `memory.search: writes_parked` in `degraded`, as `admit` names one; with
    `published_history` as well (`admit_review_rows`), either answers 503 instead. Those
    reads' conditions pass over every revision of `namespaces`, so the wait runs as private
    work: it counts in no `Server-Timing` and leaves no span, metric or log record of its
    own until it ends (`diagnostics.private_work`). Once it ends, a wait that waited records
    its time and outcome in `loom.pg.search_wait_ms`, as `admit_seen` records a wait at the
    barrier (`_Waited` says when it waited)."""
    if not pg.enabled() or not namespaces:
        return False
    waited = _Waited()
    try:
        found = await _admit_found(
            org,
            _readable_find(org, namespaces, owed, scope=scope, parked=parked, read=read),
            owed=owed,
            deadline=deadline,
            parked=parked,
            published_history=published_history,
            marked=marked,
            waited=waited,
        )
    except ProjectionBehindError:
        waited.record(waited.failure)
        raise
    waited.record("passed")
    return found


async def admit_own(
    org: str,
    namespaces: Sequence[str],
    *,
    owed: int,
    deadline: float,
    parked: pg_memory.Parked | None = None,
    published_history: bool = False,
    marked: bool = False,
) -> bool:
    """`admit_readable`'s wait over the caller's own revisions of `namespaces` alone, the
    derived shadows a read serves but does not list (`split_by_scope`): those its writer
    (`provenance.writer_actor`, the writer the label scope's own-row term names) wrote, by
    the writer each delivery and delivery marker carries (`pg_memory.own_unpublished`), so
    a read right after the caller's labelled write reads it. Another writer's revision there
    holds no wait, costs no read and names no parked write, whoever may read it: the read
    serves what ClickHouse held before it. More of the caller's own than
    `pg_memory.UNPUBLISHED_MAX` hold the read to its deadline. Nothing without a writer,
    whose writes carry none. It records no `loom.pg.search_wait_ms` sample: the private
    work it runs as drops one, and it records none after (`_Waited`)."""
    find = _own_find(org, namespaces, owed, parked=parked)
    if not pg.enabled() or find is None:
        return False
    return await _admit_found(
        org,
        find,
        owed=owed,
        deadline=deadline,
        parked=parked,
        published_history=published_history,
        marked=marked,
        waited=_Waited(),
    )


# Finds the revisions a wait follows, given whether it reads the markers.
_Find = Callable[[bool], Awaitable[pg_memory.Pending | None]]


def _readable_find(
    org: str,
    namespaces: Sequence[str],
    owed: int,
    *,
    scope: LabelScope,
    parked: pg_memory.Parked | None,
    read: ReadFilters = WHOLE_NAMESPACE,
) -> _Find:
    """The find of `admit_readable` and `unsettled`: the revisions of `namespaces` whose
    journal rows `scope` admits, inside the read scope `read` (`_unpublished`)."""

    async def find(marked: bool) -> pg_memory.Pending | None:
        return await _unpublished(
            org, namespaces, owed, scope=scope, marked=marked, parked=parked, read=read
        )

    return find


def _own_find(
    org: str, namespaces: Sequence[str], owed: int, *, parked: pg_memory.Parked | None
) -> _Find | None:
    """The find of `admit_own` and `unsettled`: the revisions of `namespaces` the caller's
    writer (`provenance.writer_actor`) committed (`pg_memory.own_unpublished`). None with no
    name, or no writer, whose writes carry none."""
    actor = provenance.writer_actor() if namespaces else ""
    if not actor:
        return None

    async def find(marked: bool) -> pg_memory.Pending | None:
        return await pg_memory.own_unpublished(
            org, namespaces, owed, actor=actor, marked=marked, parked=parked
        )

    return find


async def _admit_found(
    org: str,
    find: _Find,
    *,
    owed: int,
    deadline: float,
    parked: pg_memory.Parked | None,
    published_history: bool,
    marked: bool,
    waited: _Waited,
) -> bool:
    """The wait of `admit_readable` and `admit_own` over the revisions `find` finds, as
    private work, and whether the rest of the read goes sequentially. `waited` begins
    where it waits."""
    with private_work(logs_after=True), op_named():
        found, held = await _wait_readable(
            org,
            find,
            owed=owed,
            deadline=deadline,
            parked=parked,
            published_history=published_history,
            marked=marked,
            waited=waited,
        )
    if held:
        note_parked()
    return found


class _Waited:
    """When `admit_readable`'s wait began to wait, if it did, and the outcome it records if
    it fails: `unpublished` when a delivery it waited for parked under `published_history`,
    else `deadline`. Recorded once the private work ends, which drops a metric recorded
    inside it. It begins at a revision it keeps that is owed or unconfirmed, or at a read
    again of a name holding more than one read takes (`pg_memory.UNPUBLISHED_MAX`),
    whoever's revisions those are, within the bound `admit_readable` states. A wait that
    found nothing to wait for records nothing, and neither does a refusal of a parked
    delivery, as at the barrier."""

    def __init__(self) -> None:
        self.since: float | None = None
        self.failure = "deadline"

    def begin(self) -> None:
        if self.since is None:
            self.since = time.monotonic()

    def refuse(self) -> None:
        """A refusal of a parked delivery, which records nothing."""
        self.since = None

    def record(self, outcome: str) -> None:
        if self.since is not None:
            pg_pipeline.record_search_wait(outcome, _ms_since(self.since))


async def _wait_readable(
    org: str,
    find: _Find,
    *,
    owed: int,
    deadline: float,
    parked: pg_memory.Parked | None,
    published_history: bool,
    marked: bool,
    waited: _Waited,
) -> tuple[bool, bool]:
    """The wait of `_admit_found`: whether it found a revision, and whether one of them
    holds a parked delivery. `waited` begins where it waits."""
    listing = await unconfirmed.listing()
    confirming = listing if listing is not None and not listing.shared else None
    found, deadline = await _readable(
        find, marked=marked or listing is not None, deadline=deadline, waited=waited
    )
    held = found.parked
    if held and published_history:
        waited.refuse()
        raise ProjectionBehindError(_PARKED)
    owing: dict[str, list[int]] = {}
    for u in found.revisions:
        if not u.marker:
            owing.setdefault(u.namespace, []).append(u.seq)
    for namespace, seqs in sorted(owing.items()):
        waited.begin()
        await wait_searchable(org, namespace, max(seqs), deadline=deadline, owed=owed, seqs=seqs)
        # A wait ends without a delivery that parked while it ran.
        if published_history:
            if await pg_memory.search_backlog(
                org, namespace, max(seqs), owed, seqs=seqs, include_parked_history=True
            ):
                waited.failure = "unpublished"
                raise ProjectionBehindError(_BEHIND)
        elif parked and not held:
            held = await pg_memory.parked_among(org, namespace, seqs, owed, parked)
    if confirming is not None and found.revisions:
        ids: dict[str, set[int]] = {}
        for u in found.revisions:
            if u.marker:
                ids.setdefault(u.namespace, set()).add(u.marker)
        kept = unconfirmed.Kept(
            {namespace: frozenset(marks) for namespace, marks in ids.items()},
            {namespace: frozenset(seqs) for namespace, seqs in owing.items()},
        )
        waited.begin()
        await wait_kept(org, kept, confirming, deadline=deadline)
    return bool(found.revisions), held


async def _readable(
    find: _Find, *, marked: bool, deadline: float, waited: _Waited
) -> tuple[pg_memory.Pending, float]:
    """What `find` finds, read again until `deadline` while a name holds more owed
    deliveries or markers than it reads, or there are more than it reads in all, and
    `deadline` moved on by the time those reads took. 503 PROJECTION_BEHIND at the
    deadline. A read again is a wait (`waited`)."""
    pause = 0.005
    while True:
        started = time.monotonic()
        found = await find(marked)
        deadline += time.monotonic() - started
        if found is not None:
            return found, deadline
        waited.begin()
        if time.monotonic() >= deadline:
            raise ProjectionBehindError(
                "Too many earlier writes are still being published. Try again shortly."
            )
        await asyncio.sleep(min(pause, max(0.0, deadline - time.monotonic())))
        pause = min(pause * 2, 0.05)


async def _unpublished(
    org: str,
    namespaces: Sequence[str],
    owed: int,
    *,
    scope: LabelScope,
    marked: bool,
    parked: pg_memory.Parked | None,
    read: ReadFilters,
) -> pg_memory.Pending | None:
    """What `pg_memory.unpublished` finds of `namespaces` under `scope` and `read`, sent
    once its probe (`pg_memory.unpublished_any`) found something: None while a name holds
    more owed deliveries or markers than it reads."""
    if not await pg_memory.unpublished_any(
        org, namespaces, owed, marked=marked, parked=parked is not None
    ):
        return pg_memory.Pending([], False)
    return await pg_memory.unpublished(
        org, namespaces, owed, marked=marked, scope=scope, parked=parked, read=read
    )


_PARKED = "A memory delivery is parked. Ask an operator to restore publication before retrying."
_BEHIND = "A memory delivery has not reached ClickHouse yet. Try again shortly."


async def admit_review_rows(
    org: str,
    namespaces: Sequence[str],
    *,
    check_markers: bool = False,
    scope: LabelScope | None = None,
) -> bool:
    """Wait for committed memory rows and return whether the read needs sequential reads,
    refusing while a delivery owing one is parked: for a read whose answer turns on a row
    ClickHouse lacks. A missing proposal or duplicate could otherwise look like an empty
    queue. `scope`, as `admit` takes it: a name whose rows it may leave out waits for, and
    refuses over, the revisions it admits alone (`admit_readable`), and a derived shadow
    the read serves but does not list, the caller's own alone (`admit_own`), on the
    deadline of the others. `check_markers` reads the markers without a replicated
    ClickHouse too."""
    split = split_by_scope(namespaces, scope)
    rest = bool(split.apart or split.own)
    deadline = wait_deadline(None, None)
    sequential = False
    if split.whole or not rest:
        listing = await unconfirmed.listing()
        owed = pg_memory.MEMORY_ROW
        # A release makes a parked row due again. Check both states in the same snapshot.
        seen = await pg_memory.barrier(
            org, split.whole, owed, parked="history", marked=check_markers or listing is not None
        )
        if seen.parked:
            raise ProjectionBehindError(_PARKED)
        # With no name apart and no shadow waited on for the caller's own writes, the wait
        # starts after the barrier, as `admit`'s does.
        sequential = await admit_seen(
            org,
            split.whole,
            seen,
            listing,
            None,
            owed,
            require_published_history=True,
            deadline=deadline if rest else None,
        )
    if scope is None or not rest:
        return sequential
    readable = await admit_readable(
        org,
        split.apart,
        owed=pg_memory.MEMORY_ROW,
        scope=scope,
        deadline=deadline,
        parked="history",
        published_history=True,
        marked=check_markers,
    )
    own = await admit_own(
        org,
        split.own,
        owed=pg_memory.MEMORY_ROW,
        deadline=deadline,
        parked="history",
        published_history=True,
        marked=check_markers,
    )
    return readable or own or sequential


async def unsettled(
    org: str,
    namespaces: Sequence[str],
    owed: int,
    *,
    parked: pg_memory.Parked,
    scope: LabelScope,
) -> bool:
    """Whether a revision of `namespaces` still owes ClickHouse one of `owed`, holds a
    parked delivery of the kind `parked` names, or holds an unconfirmed marker, judged as
    `admit` under `scope` waits: in a name whose rows the scope may leave out, of the
    revisions it admits alone, read as private work (`pg_memory.unpublished`, sent once its
    probe found something; a name holding more than it reads counts as unsettled), and in
    a derived shadow the read serves but does not list, of the caller's own alone
    (`pg_memory.own_unpublished`, `admit_own`). For a read that withholds what a write it
    waited past may change."""
    split = split_by_scope(namespaces, scope)
    if split.whole:
        seen = await pg_memory.barrier(org, split.whole, owed, parked=parked, marked=True)
        if seen.behind or seen.parked or seen.marked:
            return True
    finds = [
        _readable_find(org, split.apart, owed, scope=scope, parked=parked) if split.apart else None,
        _own_find(org, split.own, owed, parked=parked),
    ]
    for find in filter(None, finds):
        with private_work(logs_after=True), op_named():
            found = await find(True)
        if found is None or found.revisions or found.parked:
            return True
    return False


async def admit_seen(
    org: str,
    namespaces: Sequence[str] | None,
    seen: pg_memory.Barrier,
    listing: unconfirmed.Listing | None,
    cap_s: float | None,
    owed: int = pg_memory.SEARCHED,
    *,
    parked: pg_memory.Parked | None = None,
    require_published_history: bool = False,
    deadline: float | None = None,
) -> bool:
    """The wait `admit` describes, for what a statement of the barrier's kind saw (`seen`,
    read under `listing`), and whether the rest of the read goes sequentially. The search
    overlay's gap read (`server.memory.app.search.overlay`) waits here too, for the
    namespaces past its cap that hold an owed delivery, but under a read scope narrowed to
    a user or a session, where it waits for the revisions the caller reads there
    (`admit_readable`), and confirms the markers of `namespaces`, those it does not overlay,
    up to `seen.marked`.
    With `require_published_history`, which `admit_review_rows` passes, every delivery
    through that generation must be published, including any that parked while the wait
    ran. `deadline`, as `admit` takes it."""
    confirming = listing if listing is not None and not listing.shared else None
    if not seen.behind and not (confirming and seen.marked):
        return bool(seen.marked)
    started = time.monotonic()
    deadline = wait_deadline(deadline, cap_s)
    failure = "deadline"
    try:
        for namespace, through in sorted(seen.behind.items()):
            await wait_searchable(org, namespace, through, deadline=deadline, owed=owed)
            # A release can publish a parked delivery with a new replica marker.
            # Check both delivery states before confirming those markers.
            if require_published_history and await pg_memory.search_backlog(
                org, namespace, through, owed, include_parked_history=True
            ):
                failure = "unpublished"
                raise ProjectionBehindError(
                    "A memory delivery has not reached ClickHouse yet. Try again shortly."
                )
        if confirming is not None:
            await wait_confirmed(
                org, namespaces, seen.marked, seen.behind, confirming, deadline=deadline
            )
    except ProjectionBehindError:
        pg_pipeline.record_search_wait(failure, _ms_since(started))
        raise
    pg_pipeline.record_search_wait("passed", _ms_since(started))
    if (
        parked
        and not seen.parked
        and await pg_memory.parked_in(org, list(seen.behind), owed, parked)
    ):
        note_parked()
    return True


def note_parked() -> None:
    degradations.partial("memory.search", "writes_parked")


def _ms_since(started: float) -> float:
    return (time.monotonic() - started) * 1000


# The wait's name in a report's `skipped` lines and, for audit and validate, coverage.
PROJECTION = "projection"


class _Covered(NamedTuple):
    """The names the enclosing `published_reads` waited for in `org`: `whole` at their
    barrier (None: every name, its caller having found Postgres down), and `apart` by the
    revisions its scope admits alone, which cover a nested wait under a scope but not one
    for every revision. A nested report may also read a shadow the enclosing one did not
    wait for."""

    org: str
    whole: frozenset[str] | None
    apart: frozenset[str]


_published: ContextVar[_Covered | None] = ContextVar("pg_published_reads", default=None)


# What `published_reads` raises when its wait fails and it was given no `skip`.
UNPUBLISHED_ERRORS = (
    ProjectionBehindError,
    pg.PostgresUnavailableError,
    pg.PgPoolBusyError,
)
_UNPUBLISHED = {
    ProjectionBehindError.code: "ClickHouse has not yet published every write the "
    "namespace committed; the report reads what it holds",
    pg.PostgresUnavailableError.code: "the Postgres authority did not answer; the report "
    "reads what ClickHouse holds, which may miss committed writes",
    pg.PgPoolBusyError.code: "every Postgres connection of this process stayed in use; the "
    "report reads what ClickHouse holds, which may miss committed writes",
}


@asynccontextmanager
async def published_reads(
    org: str,
    namespaces: Sequence[str],
    skip: Callable[[str], None] | None = None,
    *,
    down: bool = False,
    scope: LabelScope | None = None,
    cap_s: float | None = None,
) -> AsyncIterator[None]:
    """A report's reads of ClickHouse under Postgres: they start once ClickHouse holds every
    revision committed in `namespaces` so far (`admit`; a parked delivery is not waited for)
    and read sequentially when the barrier says so (a delivery owed or an unconfirmed
    marker). Past the wait, with Postgres down or with this process's pool full, the call
    fails with that 503, or, given `skip`, reads what ClickHouse holds and reports why
    through `skip`. A nested read waits only for the namespaces no enclosing one covers: one
    waited for under a scope covers a nested read under a scope, not one that waits for
    every revision. A caller that found Postgres down can suppress the wait with `down`;
    one whose own budget ends first caps the wait at `cap_s` (`admit`), which then fails as
    one past LOOM_PG_PROJECTION_WAIT_MS does. `scope`, the request's label scope of what the
    reads serve, as `admit` takes it: in a name whose rows it may leave out, only the
    revisions it admits are waited for, and in the derived shadow of each target it reads a
    label set of but `namespaces` does not list, only its caller's own revisions. On
    ClickHouse, the reads as they are."""
    covered = _published.get()
    whole: frozenset[str] = frozenset()
    apart: frozenset[str] = frozenset()
    if covered is not None and covered.org == org:
        if covered.whole is None:
            yield
            return
        whole, apart = covered.whole, covered.apart
        done = whole if scope is None else whole | apart
        namespaces = [name for name in namespaces if name not in done]
        if not namespaces:
            yield
            return
    sequential = True
    if not down:
        try:
            sequential = await admit(org, namespaces, cap_s=cap_s, scope=scope)
        except UNPUBLISHED_ERRORS as e:
            if skip is None:
                raise
            skip(f"{e.code}: {_UNPUBLISHED[e.code]}")
    left_out = split_by_scope(namespaces, scope).apart
    waited = _Covered(org, whole.union(namespaces).difference(left_out), apart.union(left_out))
    token = _published.set(_Covered(org, None, frozenset()) if down else waited)
    try:
        with sequential_reads() if sequential else nullcontext():
            yield
    finally:
        _published.reset(token)


def _judged_by_authority(hit: Any) -> bool:
    """A hit the Postgres authority can judge: a fact or anchor row of `loom.memory`, not
    a promoted `_shared` row."""
    return hit.source in ("fact", "anchor") and not is_shared_row(hit)


def doc_key(h: Any, namespace: str) -> tuple[str, str, str, str, str]:
    """A hit's (namespace, agent, user_id, session_id, memory_key), the namespace the one
    its row is in (`stored_namespace`): a labelled row's head is in its target's derived
    shadow, not in the target the hit is served under. Requires `_row_identity`."""
    return (hit_row(h, namespace)[0], *h._row_identity, h.memory_key)


def doc_version(h: Any) -> int:
    """The version of the stored row a hit's document was built from."""
    return int(h.version or h._row_version)


def _digest_diverges(head_digest: str, served_digest: str) -> bool:
    """Whether the head holds a different body than the one this hit served."""
    return is_content_hash(served_digest) and head_digest != served_digest


def head_current(hit: _MemorySearchHit, head: dict[str, Any]) -> bool:
    """A vector rewrite advances the search copy without changing its memory.
    For a matching body, check what the copy says about the head. Repeated
    rewrites can advance the copy by more than one version."""
    version = int(head.get("version") or 0)
    if version < hit._reviewed_version:
        return False
    stored = doc_version(hit)
    if version == stored:
        return True
    # A promotion or edit can keep the same body and change its type.
    # An unshared copy must also have the same effective source.
    shared = is_shared_row(hit)
    kind, status, source, verified = hit._row_fact or (
        hit.memory_type,
        hit.status,
        hit.source_class,
        hit.verified,
    )
    if kind != head.get("memory_type", kind):
        return False
    if not shared and fenced_class(source) != fenced_class(str(head.get("source_class", source))):
        return False
    if version > stored:
        return True
    if not version or hit._row_tags is None:
        return False
    if shared:
        # A promoted copy has its own lifecycle and carries no tags.
        return not hit._row_tags
    return (
        "tags" in head
        and set(hit._row_tags) == set(head["tags"])
        and status == head.get("status")
        and verified
        == attests(
            head.get("verified_by"),
            hash_text(head.get("verified_sha256")),
            hash_text(head.get("content_sha256")),
        )
    )


def head_holds_hit(
    head: dict[str, Any], hit: _MemorySearchHit, served: str, *, require_current: bool
) -> bool | None:
    """True for this body, False for a known mismatch, None for another revision.
    A review or a match by name must also survive a newer revision. An edit to tags alone keeps
    the same body on either a personal or a shared row."""
    if require_current and not head_current(hit, head):
        return False
    digest = hash_text(head.get("content_sha256"))
    if int(head.get("version") or 0) != doc_version(hit) and not (
        is_content_hash(digest) and digest == served
    ):
        return False if require_current else None
    return not _digest_diverges(digest, served)


def doc_sha256(h: Any) -> str:
    """The content hash of the stored row a hit's text came from, which the head must
    hold; '' where the leg read none, where it is no content hash, and for a hit showing
    a chunk's passage, which the chunk is judged by. A hit read back from a parked page
    has none here: the page keeps it as the hit's guidance digest (`search_pages.parked_row`)
    and the page's head read drops a hit whose head holds another
    (`head_holds_hit`)."""
    sha = hash_text(h._row_content_sha256)
    return sha if h._row_chunk is None and is_content_hash(sha) else ""


class Verdict(enum.IntEnum):
    """What the authority says of a search hit (`stale_flags`). A truthy one drops it."""

    SERVED = 0
    # Its key's head no longer shows what its document was built from: counted.
    STALE = 1
    # Its key's head is one the caller's label scope leaves out, whatever that head holds:
    # the hit answers as one of a key with no head, counted nowhere (`validate`).
    HIDDEN = 2


async def stale_flags(org: str, namespace: str, hits: list[Any]) -> list[Verdict]:
    """For each hit, what the authority says of it (`Verdict`); each served without the
    Postgres authority."""
    if not pg.enabled() or not hits:
        return [Verdict.SERVED] * len(hits)
    judged = [_judged_by_authority(h) for h in hits]
    # A chunk made into its row's hit shows the chunk's type: its row is checked by any type.
    full = {
        i: (
            *doc_key(h, namespace),
            "" if h._chunk_typed else h.memory_type,
            doc_version(h),
            doc_sha256(h),
        )
        for i, h in enumerate(hits)
        if judged[i] and h._row_identity is not None
    }
    # A hit showing a set chunk's passage: its writer's current value must still cut it.
    chunked = {
        i: (
            hit_row(h, namespace)[0],
            h._row_chunk[0],
            h._row_chunk[1],
            h.memory_key,
        )
        for i, h in enumerate(hits)
        if judged[i] and h._row_chunk is not None
    }
    (live, hidden), (heads, apart) = await asyncio.gather(
        pg_memory.live_versions(org, list(set(full.values()))),
        pg_memory.chunk_heads(org, list(set(chunked.values()))),
    )
    # Cut each writer's heads once, as far as the furthest chunk the page shows, so a chunk
    # written before the chunk cap was lowered still matches.
    furthest: dict[tuple[str, str, str, str], int] = {}
    for i, key in chunked.items():
        _, _, index, _ = hits[i]._row_chunk
        furthest[key] = max(furthest.get(key, 0), index + 1)
    cut: dict[tuple[str, str, str, str], set[tuple[int, str]]] = {
        key: {
            identity
            for value, memory_type in versions
            for identity in set_chunk_identities(
                value, memory_type, key[3], at_least=furthest.get(key, 0)
            )
        }
        for key, versions in heads.items()
    }
    out = []
    for i, h in enumerate(hits):
        if not judged[i]:
            out.append(Verdict.SERVED)
        elif i not in full and i not in chunked:
            out.append(Verdict.STALE)  # its identity was not read: fail closed
        elif full.get(i) in hidden:
            out.append(Verdict.HIDDEN)
        elif i in full and full[i] not in live:
            out.append(Verdict.STALE)
        elif i in chunked and tuple(h._row_chunk[2:]) not in cut.get(chunked[i], set()):
            # A passage whose row the hit names is judged by that row's head, which the
            # checks above found live and admitted. Of one it does not name, a head of its
            # writer the scope leaves out, in any session, may be the one that cuts it.
            unnamed = i not in full and chunked[i] in apart
            out.append(Verdict.HIDDEN if unnamed else Verdict.STALE)
        else:
            out.append(Verdict.SERVED)
    return out


# A refill's dropped hits, the page's kept ones, the remainder left and the hits added.
_Refilled = tuple[list[Any], list[Any], list[Any], list[Any]]


def _refill(
    ctx: SearchContext, page: list[Any], tail: list[Any], stale: Sequence[int], *, named: bool
) -> _Refilled:
    """Select from checked candidates before deciding if another read is needed."""
    gone_hits = [h for h, s in zip(page + tail, stale, strict=True) if s]
    gone_ids = {id(h) for h in gone_hits}
    kept = [h for h in page if id(h) not in gone_ids]
    rest = [h for h in ctx.page_tail if id(h) not in gone_ids]
    # A stale row holds nothing: what a key holds is read from the rows left.
    fills = {id(h) for h in without_held_values([*kept, *rest])}
    eligible = [h for h in tail if id(h) in fills]
    count = len(page) - len(kept)
    # A surviving name still consumes a place when an ordinary hit goes stale.
    if not named or not count:
        return gone_hits, kept, rest, eligible[:count]
    session_cap = int(ctx.actual_work.get("diversify_session_cap") or 0)
    added = fill_places(
        ctx.input,
        kept,
        eligible,
        count,
        session_cap=session_cap,
        per_key_cap=rows_per_key(ctx.query_shape),
    )
    return gone_hits, kept, rest, added


def _reads_on(
    ctx: SearchContext,
    page: list[Any],
    tail: list[Any],
    refilled: _Refilled,
    *,
    named: bool,
) -> bool:
    """Whether a page that holds a name checks the rest of the ranked remainder: a page hit
    went stale and the checked part cannot fill its place, or a speaker or a fact that
    displaces a chunk can occur anywhere in the pool."""
    _, kept, _, added = refilled
    rebalance = getattr(ctx.input, "per_speaker_quota", None) or getattr(
        ctx.input, "chunk_cap_share", None
    )
    return (
        named
        and len(tail) < len(ctx.page_tail)
        and len(kept) < len(page)
        and (len(kept) + len(added) < len(page) or bool(rebalance))
    )


def _held(refilled: _Refilled) -> int:
    """How many hits a refilled page holds."""
    _, kept, _, added = refilled
    return len(kept) + len(added)


async def _read_apart[T](read: Coroutine[Any, Any, T]) -> T:
    """`read`'s answer, read as private work that leaves on the request only the mark of a
    check it could not verify (`namespace_labels.judged_apart`), with a tally of its own."""
    with (
        namespace_labels.judged_apart(seeded=True, logs_after=True),
        op_named(),
        coverage_tally.collect(),
    ):
        return await read


async def _filled_apart(
    ctx: SearchContext,
    org: str,
    namespace: str,
    page: list[Any],
    checked: int,
    filled: _Refilled,
    verdicts: list[Verdict],
    *,
    places: int,
    named: bool,
) -> _Refilled:
    """`filled` with up to `places` hits on its page, chosen from the whole remainder past
    the `checked` part too, for a page whose hidden hits alone leave it short or send it on
    to the rest. That read leaves nothing on the request (`_read_apart`). A hit it drops is
    not served and stays in the remainder, as one no read judged."""
    more = await _read_apart(stale_flags(org, namespace, ctx.page_tail[checked:]))
    gone_hits, kept, rest, _ = filled
    _, _, _, added = _refill(ctx, page, ctx.page_tail, [*verdicts, *more], named=named)
    return gone_hits, kept, rest, added[: places - len(kept)]


def count_dropped(hits: Iterable[Any], namespace: str, counted: StaleVersions) -> int:
    """How many of `hits`, each left out of the answer and read with its row identity, are
    of a version not in `counted` yet, which gains them."""
    new = 0
    for hit in hits:
        doc, version = doc_key(hit, namespace), doc_version(hit)
        new += counted.get(doc) != version
        counted[doc] = version
    return new


async def validate(ctx: SearchContext) -> list[Any]:
    """Drop the stale memory hits from the page and refill it from the remainder,
    updating `final_hits`, `page_tail`, `candidates_total`, `candidate_notes`,
    `stale_dropped` and `stale_versions` on `ctx`. A replaced row whose text its key still
    holds fills no place and stays in the remainder. A hidden hit (`Verdict.HIDDEN`) leaves
    as a row no leg found and its place is filled as a stale hit's is; the page's counts,
    names and reads are decided as if it were served, and a read on for its place alone is
    private (`_filled_apart`). The page as it is without the Postgres authority."""
    page: list[Any] = ctx.final_hits
    if not pg.enabled():
        return page
    org, namespace = ctx.input.org, ctx.input.namespace
    # Rejected versions of the same named fact can fill an entire page.
    # Check the other matches and leave room for ordinary replacements.
    named = any(map(is_named_match, page))
    extra = sum(is_replaced(h) or (named and is_named_match(h)) for h in ctx.page_tail)
    tail = ctx.page_tail[: len(page) + extra]
    verdicts = await stale_flags(org, namespace, page + tail)
    lost = sum(
        is_named_match(h) and v == Verdict.STALE
        for h, v in zip(page, verdicts[: len(page)], strict=True)
    )

    def refill(checked: list[Any]) -> tuple[_Refilled, _Refilled]:
        """The page refilled from `checked`, and as it is if the hidden hits were served."""
        filled = _refill(ctx, page, checked, verdicts, named=named)
        if Verdict.HIDDEN not in verdicts:
            return filled, filled
        stale = [v == Verdict.STALE for v in verdicts]
        return filled, _refill(ctx, page, checked, stale, named=named)

    filled, as_served = refill(tail)
    if _reads_on(ctx, page, tail, as_served, named=named):
        verdicts.extend(await stale_flags(org, namespace, ctx.page_tail[len(tail) :]))
        filled, as_served = refill(ctx.page_tail)
    elif _reads_on(ctx, page, tail, filled, named=named) or (
        len(tail) < len(ctx.page_tail) and _held(filled) < _held(as_served)
    ):
        # Only the hidden hits' places send the page on, or leave it shorter than it is
        # if they were served.
        filled = await _filled_apart(
            ctx,
            org,
            namespace,
            page,
            len(tail),
            filled,
            verdicts,
            places=_held(as_served),
            named=named,
        )
    gone_hits, kept, rest, added = filled
    stale_hits, served_kept, _, served_added = as_served
    if named and len(served_kept) < len(page):
        ctx.name_rejected = bool(lost)
        # A replacement that is itself a name already gets the same checks.
        ctx.named_replacements = {id(h) for h in served_added if not is_named_match(h)}
    kept += added
    used = {id(h) for h in kept}
    # The remainder a next page serves: the rows neither used nor dropped.
    ctx.page_tail = [h for h in rest if id(h) not in used]
    ctx.final_hits = kept
    ctx.stale_dropped += len(stale_hits)
    # `candidates_total` counts distinct rows: a row goes when none of its hits is left.
    gone = {hit_row_key(h) for h in gone_hits}
    gone -= {hit_row_key(h) for h in kept} | {hit_row_key(h) for h in ctx.page_tail}
    ctx.candidates_total = max(0, ctx.candidates_total - len(gone))
    ctx.candidate_notes -= gone
    ctx.stale_versions |= {
        doc_key(h, namespace): doc_version(h) for h in stale_hits if h._row_identity is not None
    }
    record_page(ctx)  # the page as validated, before the tiers and the floor
    return kept

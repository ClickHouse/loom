"""The memories a search under an audience withheld: the candidates of the caller's
namespaces the audience cut, counted for the answer's coverage and served nowhere.

`launch` sends the main vector search of each such namespace (`_SearchRun.audience_cut`)
beside the home legs, its fact leg alone, with the request's query and filters, under the
request's query tag with a step of its own (`query_step_tag`) and without the counters of
the search, so the work the answer reports is the home search's. Its fact statement
records nothing in the request's vector report (`SearchQuery.reports_vector_leg`), so the
answer's coverage names the vector method only of the namespaces the audience reads, and
no note of how a cut namespace was ranked fails the count. The leg is scored in the
home search's mode, so its scores and the pool's are on one scale: the planes that decide
the mode stay in its mask (`_side_planes`). A mode that fuses no lexical rank into the
fact statement sends the lexical recall statement beside it too. `count` joins those
reads once the main pool is ranked and counts under `audience`, in the open tally, each
memory that ranks at or above the pool's `top_k`-th hit, or every one when the pool holds
fewer. Their rows never enter the pool, so the page the search serves is a whole page of
rows the audience reads.

The rows of each namespace's shadow whose label sets the caller reads and the audience
does not (`LabelScope.withhold`), in the namespaces the search reads or the audience cut,
are read beside them the same way, one fact leg a namespace over those rows alone
(`label_scope.withheld_scope`), and counted under `label` by their shadow. A count that
read a shadow settles it (`coverage_tally.labels_counted`); one that did not leaves the
tally marked. Those reads run in a task of their own, joined apart from the reads of the
cut namespaces, so either count stands when the other is not sent, fails or runs past the
wait. The namespaces' label scopes load once, in a task of their own under the count's
step, whose result this task and the reads of the cut namespaces both await; each sends
its reads only then, when the pool has a free slot for each of their statements, and
`count` stops the load once it has joined both.

An audience also costs the search the rows of each user (`user_id` other than `-`) of
every namespace it reads, cut or not: a read for an audience serves the rows of no user.
No count covers those, so one more statement beside the reads asks whether the namespaces
hold any live one in a status the search serves that the request reads under its
audience's removals, a row of each namespace's label scope or of a label set the audience
withheld there (`embeddings.holds_user_rows`), and when they do the tally is marked. A row
the caller is not served marks nothing.

The count is what those reads held, a bound in neither direction: the fact leg over the
namespaces' search copies, without the pools added after the main leg, the Postgres overlay
or the deliveries a Postgres authority still owes them. Only a search's first pass over its
fan-out counts: a re-read or a sub-query pass shares its tally and adds nothing. The reads
start only when the ClickHouse pool has a free slot for each statement they send at once
(`pool_has_room`), and the pool waits for them `coverage_tally.COUNT_WAIT_S` at most once
it is ranked, then stops them and the scope load they share. A read not sent for want of a
slot, one that fails or runs past that wait, or one that notes a part of it failed open,
leaves the page served, is noted `audience_uncounted`, and marks the tally
(`coverage_tally.audience_count_failed`); its own notes stay out of the answer, which
serves no row of it. Cut namespaces past the fan-out's cap mark the tally too.

A request an assistant answer makes with its token reads only the answer's set, so its
fan-out cuts none of the namespaces the answer's audience cut from that set. Those, the
answer's cut (`coverage_tally.carried`), up to the fan-out's cap, are read the same way
whatever the search's scope, in a task of their own run apart from the search's reply
(`coverage_tally.apart`), and each memory that ranks at or above the pool's `top_k`-th hit
is counted into the answer's cut alone (`coverage_tally.rank_withheld` with `carried`),
never into the tally. Beside them, the rows of the shadows of the namespaces the search
reads whose label sets name a namespace of that cut, which the asker reads and the
answer's token does not, are judged in label scopes of their own
(`namespace_labels.judged_for_asker`), read the same way over those rows alone, and
counted into the answer alone under `label` (`_asker_labelled`). Each of those counts is
sent only when the pool has a free slot for each of its statements, and one not sent,
failed or past the wait counts nothing and marks nothing.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Sequence
from dataclasses import replace
from typing import Any, NamedTuple

from server.auth import namespace_labels, reach
from server.auth.fanout import AudienceCut
from server.core import label_scope, request_work
from server.core.background import create_deferred_task, gather_or_cancel
from server.core.ch import pool_has_room, query_step_tag, stops_when_cut
from server.core.label_scope import LabelScope
from server.core.naming import shadow_of
from server.knowledge.app import coverage_tally
from server.memory.app import retrieval
from server.memory.app.search import type_check, vector_legs
from server.memory.app.search.context import SearchContext
from server.memory.app.search.scope import _retain_task_result
from server.memory.domain.temporal_sql import served_statuses
from server.memory.store import embeddings
from server.observability import degradations
from server.settings import settings

log = logging.getLogger(__package__)

# The planes that decide a search's mode (`retrieval.search._apply_plane_mask`), none of
# which reads a chunk or a record: a mode whose plane is off is scored as `semantic`, on
# another scale than its own (an `rrf` score is a reciprocal rank).
_MODE_PLANES = ("lexical", "graph", "temporal")
# What the answer's `degraded` says of a read a part of which failed open: the note that
# part made names a store or a provider, and stays in the log.
_FAILED_OPEN = "part of the read failed open"


class _FailedOpen(Exception):
    """Part of a read of what the audience withheld failed open: the notes it made."""


class _Reads(NamedTuple):
    """What the reads of the cut namespaces found: whether a namespace the search reads
    holds a row of one user, and each cut namespace's fact-leg hits."""

    user_rows: bool
    cut: list[tuple[str, list[Any]]]


class _Counts(NamedTuple):
    """The tasks `launch` started, each joined on its own by `count`: the reads of the cut
    namespaces (`_reads`) and those of each namespace's rows the audience withheld for
    their label (`_labelled`), None for a search that reads no fan-out; those of the
    answer's cut (`_carried_reads`), None when there is none or the pool had no room for
    them; those of the rows labelled with the answer's cut (`_asker_labelled`), None when
    there is no such cut; and the load of the fan-out's label scopes the first two await
    (`_loaded`), which `count` stops once it has joined them."""

    cut: asyncio.Task[_Reads | None] | None
    labelled: asyncio.Task[list[tuple[str, list[Any]]]] | None
    carried: asyncio.Task[list[tuple[str, list[Any]]] | None] | None = None
    asker: asyncio.Task[list[tuple[str, list[Any]]] | None] | None = None
    loaded: asyncio.Task[list[LabelScope]] | None = None


def launch(
    ctx: SearchContext, searched: Sequence[str], cut: AudienceCut | None
) -> list[asyncio.Task[Any]]:
    """Start the reads of the namespaces the audience `cut` from the search's fan-out
    beside the home legs over `searched`, and apart from them those of the rows it
    withheld for their label, those of the answer's cut (`coverage_tally.carried`) and
    those of the rows of `searched` labelled with that cut; `ctx.audience_count` keeps
    them for `count`. None is sent when the request has no
    audience or no open tally, the pass is not its first, or under `entity_type`, which
    leaves the cut namespaces uncounted; nothing of the fan-out's when the search reads
    none (`cut` None). The reads of the cut namespaces, and those of the answer's cut, are
    not sent when the pool has no room for them; only the first marks the tally."""
    input = ctx.input
    if (
        not reach.narrowed()
        or not coverage_tally.counting()
        or input._pass_depth
        or input._merged_into_parent
    ):
        return []
    carried = coverage_tally.carried(
        input.org,
        besides={*searched, *(cut.names if cut is not None else ())},
        cap=settings.memory_search_fanout_max_namespaces,
    )
    if cut is None and not carried:
        return []
    if cut is not None and cut.uncounted:
        coverage_tally.note_audience_uncounted()
    if type_check.asked(input):
        # The cut namespaces' types are not resolved: an unfiltered count would overstate.
        if cut is not None:
            _uncounted("entity_type")
        return []
    planes = _side_planes(ctx.search_plan.planes)
    nested = replace(ctx, search_plan=replace(ctx.search_plan, planes=planes))
    statements = _statements(planes, input.search_mode)
    started: list[asyncio.Task[Any]] = []
    reads = labelled = held = asker = loaded = None
    if cut is not None:
        namespaces = [*searched, *cut.names]
        # Each namespace's label scope, loaded once for both reads below.
        loaded = create_deferred_task(_loaded(input.org, namespaces))
        reads = create_deferred_task(_reads(nested, namespaces, cut.names, loaded))
        labelled = create_deferred_task(_labelled(nested, namespaces, loaded))
        started += [loaded, reads, labelled]
    if carried and pool_has_room(statements * len(carried)):
        held = create_deferred_task(_carried_reads(nested, carried))
        started.append(held)
    if carried:
        asker = create_deferred_task(_asker_labelled(nested, list(searched), carried))
        started.append(asker)
    for task in started:
        task.add_done_callback(_retain_task_result)
    ctx.audience_count = _Counts(reads, labelled, held, asker, loaded)
    return started


async def count(ctx: SearchContext) -> None:
    """Join the reads `launch` started, each `coverage_tally.COUNT_WAIT_S` at most, and
    count their memories that rank at or above the `top_k`-th hit of the main pool
    (`ctx.all_hits`, ranked by the legs' own score), each `(namespace, memory_key)` once,
    those of a namespace the audience cut under `audience` and those of the rows it
    withheld for their label under `label`, by their shadow, which the count settles, and
    those of the answer's cut into it alone, and those of the rows labelled with that cut
    into it alone under `label`, by their shadow; mark the tally when a namespace the
    search reads holds a row of one user. The load of the label scopes the fan-out's reads
    await stops once they are joined."""
    counts: _Counts | None = ctx.audience_count
    if counts is None:
        return
    reads, labelled, held, asker = await asyncio.gather(
        _joined(counts.cut),
        _joined(counts.labelled),
        _joined(counts.carried, quiet=True),
        _joined(counts.asker, quiet=True),
    )
    if counts.loaded is not None:
        # Both readers are done: a load still running is no one's.
        counts.loaded.cancel()
    top_k = int(ctx.input.top_k)
    pool = ctx.all_hits
    floor = float(pool[top_k - 1].rank_score) if len(pool) >= top_k else float("-inf")
    if reads is not None:
        if reads.user_rows:
            coverage_tally.note_audience_uncounted()
        coverage_tally.add_withheld("audience", _ranked(reads.cut, floor))
    if labelled:
        shadows = [(shadow_of(ns), hits) for ns, hits in labelled]
        coverage_tally.add_withheld("label", _ranked(shadows, floor))
        coverage_tally.labels_counted(shadow for shadow, _ in shadows)
    if held:
        coverage_tally.rank_withheld(
            "memory",
            ctx.namespaces,
            [((ns, h.memory_key), float(h.rank_score)) for ns, hits in held for h in hits],
            [float(h.rank_score) for h in pool],
            top_k,
            carried=True,
        )
    if asker:
        coverage_tally.rank_withheld(
            "memory",
            ctx.namespaces,
            [
                ((shadow_of(ns), h.memory_key), float(h.rank_score))
                for ns, hits in asker
                for h in hits
            ],
            [float(h.rank_score) for h in pool],
            top_k,
            reason="label",
            carried=True,
        )


async def _joined[T](task: asyncio.Task[T] | None, *, quiet: bool = False) -> T | None:
    """`task`'s result, `coverage_tally.COUNT_WAIT_S` at most: None when it was not sent,
    or when it failed or is still running then, which stops it and marks the tally; with
    `quiet`, a count of the answer's cut, it marks nothing, and the search's reply reads as
    it would without it."""
    if task is None:
        return None
    try:
        return await asyncio.wait_for(task, coverage_tally.COUNT_WAIT_S)
    except Exception as e:  # noqa: BLE001 — a count that fails must not fail the page it counts for
        if quiet:
            log.debug("memory.search: the answer's cut was not counted: %r", e)
        else:
            _uncounted(e)
        return None


def _ranked(found: list[tuple[str, list[Any]]], floor: float) -> set[tuple[str, str]]:
    """Each `(namespace, memory_key)` of `found` whose hit ranks at or above `floor`."""
    return {(ns, h.memory_key) for ns, hits in found for h in hits if float(h.rank_score) >= floor}


async def _reads(
    nested: SearchContext,
    namespaces: list[str],
    cut: tuple[str, ...],
    loaded: asyncio.Task[list[LabelScope]],
) -> _Reads | None:
    """Whether any of `namespaces` holds a row of one user the search would serve its
    caller, and the main vector search of each of `cut` under `nested`'s plan, at once
    (`_gathered`). The first reads every one of `namespaces`, those the search's legs never
    reached too, under its scope (`loaded`, which `_labelled` awaits too) and under the
    scope of the label sets the audience withheld there (`_withheld`): the rows the request
    reads under its audience's removals, so a row the caller is not served marks nothing.
    It prunes by the names and applies the condition after, so the rows and bytes it reads
    grow with a row that condition leaves out: each scope it reads under decides first
    whether the request's store figures are held back
    (`request_work.withhold_store_parts_under`). None, which marks the tally, when the pool
    then has no free slot for each statement they send."""
    input = nested.input
    statuses = served_statuses(
        include_duplicates=input.include_duplicates,
        include_superseded=input.include_superseded,
        include_proposed=input.include_proposed,
    )
    with query_step_tag("audience_count"), stops_when_cut():
        own = await asyncio.shield(loaded)
        scopes = [*own, *(withheld for _ns, withheld in _withheld(namespaces, own))]
        # `withhold_store_parts_under`, not `leaves_out`: a merged granule holds the
        # shadow's first rows, so this read takes rows of sets the caller does not read.
        for scope in scopes:
            await request_work.withhold_store_parts_under(input.org, scope)
        statements = _statements(nested.search_plan.planes, input.search_mode)
        if not pool_has_room(1 + statements * len(cut)):
            _uncounted("no free ClickHouse pool slots")
            return None
        user_rows, *found = await _gathered(
            embeddings.holds_user_rows(input.org, scopes, statuses),
            *(_read(nested, ns) for ns in cut),
        )
    return _Reads(user_rows, found)


async def _carried_reads(
    nested: SearchContext, names: tuple[str, ...]
) -> list[tuple[str, list[Any]]] | None:
    """The main vector search of each of `names`, the answer's cut, read together
    (`_gathered`) under `nested`'s plan, apart from the search's reply
    (`coverage_tally.apart`): None when they failed or could not verify."""
    with query_step_tag("audience_count"), stops_when_cut():
        return await coverage_tally.apart(_gathered(*(_read(nested, ns) for ns in names)))


async def _labelled(
    nested: SearchContext, namespaces: list[str], loaded: asyncio.Task[list[LabelScope]]
) -> list[tuple[str, list[Any]]]:
    """The main vector search of the rows of each of `namespaces` the audience withheld for
    their label (`_withheld`), read together (`_gathered`) after their label scopes load
    (`loaded`, which `_reads` awaits too): none, which marks the tally, when the pool then
    has no free slot for each statement they send."""
    with query_step_tag("audience_count"), stops_when_cut():
        labelled = _withheld(namespaces, await asyncio.shield(loaded))
        statements = _statements(nested.search_plan.planes, nested.input.search_mode)
        if labelled and not pool_has_room(statements * len(labelled)):
            _uncounted("no free ClickHouse pool slots")
            return []
        return await _gathered(*(_read(nested, ns, label) for ns, label in labelled))


async def _asker_labelled(
    nested: SearchContext, namespaces: list[str], cut: tuple[str, ...]
) -> list[tuple[str, list[Any]]] | None:
    """The main vector search of the rows of each of `namespaces` whose label sets the
    answer's asker holds and the request's caller does not, each naming a namespace of the
    answer's `cut`, which the asker reads: the sets judged in label scopes of their own
    (`namespace_labels.judged_for_asker`), read together (`_gathered`) after those scopes
    load, apart from the search's reply (`coverage_tally.apart`). None when they failed or
    could not verify; none read when the pool then has no free slot for each statement."""

    async def read() -> list[tuple[str, list[Any]]]:
        with namespace_labels.judged_for_asker(cut):
            labelled = _withheld(namespaces, await _scopes(nested.input.org, namespaces))
            statements = _statements(nested.search_plan.planes, nested.input.search_mode)
            if labelled and not pool_has_room(statements * len(labelled)):
                return []
            return await _gathered(*(_read(nested, ns, label) for ns, label in labelled))

    with query_step_tag("audience_count"), stops_when_cut():
        return await coverage_tally.apart(read())


async def _gathered(*parts: Awaitable[Any]) -> list[Any]:
    """`parts` read at once. Their notes are their own: one means part of them failed
    open, so what they hold cannot be counted, and they fail as a whole. Each caller reads
    them in a block whose statements stop when the task is cancelled (`stops_when_cut`),
    under the request's query tag with a step of their own, so the request's work counts
    them (`query_step_tag`)."""
    with degradations.scoped():
        found = await gather_or_cancel(*parts)
        noted = degradations.current()
    if noted:
        raise _FailedOpen(noted)
    return found


async def _loaded(org: str, namespaces: list[str]) -> list[LabelScope]:
    """`_scopes` as a task of the count's own, which `_reads` and `_labelled` both await:
    its loads' own statements (an incarnation read, for one) run in the count's step and
    block, so the cancel `count` sends once it has joined them stops them."""
    with query_step_tag("audience_count"), stops_when_cut():
        return await _scopes(org, namespaces)


async def _scopes(org: str, namespaces: list[str]) -> list[LabelScope]:
    """The label scope of each of `namespaces`, in order, loaded in the caller's step and
    block. The gate checks and cache fills a load starts are shared work, which a cancel
    does not stop (`ch.shared_context()`)."""
    return await gather_or_cancel(*(label_scope.scope(org, [ns]) for ns in namespaces))


def _withheld(namespaces: list[str], scopes: Sequence[LabelScope]) -> list[tuple[str, LabelScope]]:
    """Each of `namespaces` whose label scope (`scopes`, in the same order) holds sets the
    audience withheld, with the scope of their rows alone (`label_scope.withheld_scope`)."""
    return [
        (ns, label_scope.withheld_scope(scope))
        for ns, scope in zip(namespaces, scopes, strict=True)
        if scope.withhold
    ]


async def _read(
    nested: SearchContext, ns: str, label: LabelScope | None = None
) -> tuple[str, list[Any]]:
    """`ns` and the hits of its main vector search, which records in no report
    (`SearchQuery.reports_vector_leg`): of the cut namespace's rows, or under `label` of
    the rows that scope reads alone, in ClickHouse, without the Postgres overlay."""
    query = replace(vector_legs._search_query_for(nested, ns), reports_vector_leg=False)
    if label is not None:
        query = replace(query, label=label, overlay=None)
    return ns, await retrieval.vector_search(query)


def _side_planes(planes: list[str]) -> list[str]:
    """The mask of the reads of the cut namespaces: the fact leg, as the taken-up read
    has it, since a chunk or a record hit would count its memory again, and those of
    `planes`, the home search's mask (empty: every plane), that keep its mode, so a cut
    memory scores as it would in the pool."""
    return ["fact", *(plane for plane in _MODE_PLANES if not planes or plane in planes)]


def _statements(planes: list[str], mode: str) -> int:
    """The statements one namespace's read sends at once under the side mask `planes`:
    the fact statement, and the lexical recall statement beside it when the mask keeps
    `lexical` and the mode fuses no lexical rank into the fact statement
    (`retrieval.search._gather_legs`)."""
    return 2 if "lexical" in planes and mode != "rrf" else 1


def _uncounted(reason: object) -> None:
    """Note that what the audience withheld went uncounted, the namespaces it cut or the
    rows it withheld for their label, and mark the tally. The answer's `degraded` names
    it; the log keeps the reason at debug level, since a full pool skips the count on every
    narrowed search."""
    log.debug("memory.search: what the audience withheld was not counted: %r", reason)
    coverage_tally.audience_count_failed(
        "memory.search", _FAILED_OPEN if isinstance(reason, _FailedOpen) else reason
    )

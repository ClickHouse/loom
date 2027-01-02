"""The sources a read drew on and how current each one's copy is, for its coverage.

Each namespace's active sources and their stored sync states are read together, each
source is judged once (`sync_health.health_rows`, with the sync intervals as they
are then), and the judged sources are kept by this process for
`runtime_overrides_refresh_seconds`, keyed by org and namespace, so a warm search reads
nothing; a namespace with no source keeps an empty entry. The reads are those of
`NamespaceReads`, as `copy_freshness` reads its stamps: one at a time per namespace,
joined by a search that misses the namespace while it runs, and left running by a search
that stops waiting for it, so it fills the cache. A worker turn that verifies its source
drops the namespace's entry (`forget`). A search whose read fails or finds more than
`SOURCE_READ_ROWS` sources, or that answered `GRACE_S` before the read did, or nearer its
own deadline, answers `SourcesUnread`: the caller then reports its documents leg partly
searched (`sources_unread`), never a source as current. A failed read is logged once,
and a read past the bound is kept as long as a listing for the namespaces it read
(`_over_bound`), so the searches that would send it again answer unread without it.
`live_sources` answers the source ids of the same read, so a search that labels its hits
by their sources' cards reads the sources once.

Each source's documents queued for its daily mining budget are counted apart
(`_queued`): the count reads every mining row of the sources FINAL, many times what the
states read costs, and what it counts changes only in the decision mining worker's
passes. Only a source whose counts every reader of its namespace may see is counted: a
mirrored source's count would cover every copy, each read only by the people its own
list admits, so it is listed without one. A count still covers every document of its
source, one the caller's labels hide included, so a request lists it only to a caller
whose label scope keeps every row of the namespace (`_queued_shown`), as
`knowledge.source.list` decides a source's mining counts. No search waits for a count:
each lists the one this process holds for the namespace when it answers, and a states
read counts a namespace again in the background once its count is `_RECOUNT_S` old, or
when it holds none. Until a first count lands the namespace's sources are listed without
one.

A source shown to every reader of its namespace is listed under its name. A mirrored
source is listed when the request reads its mirror (`ReadPlan.searched_sources`): for
every viewer of the namespace a shared source's, for its owner alone a worker source's,
and a connected or crawled source's while its owner's or operator's authority holds. The
listing is per source, as `knowledge.source.list` names every source of the namespace: a
viewer whose access list admits none of a mirrored source's copies is still told the
source's state, since its mirror was searched for them and the answer's completeness
rests on it. A search filtered by source lists the sources it selected alone.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable, Collection, Mapping, Sequence
from contextlib import suppress
from dataclasses import dataclass
from datetime import datetime
from typing import TYPE_CHECKING

from server.auth.context import set_org_keys
from server.core.background import TaskSet
from server.core.ch import set_query_tag
from server.core.datetimes import utc_now
from server.core.error_summary import error_summary
from server.core.logging_config import log_value, request_id_var
from server.core.naming import is_reserved_name
from server.core.read_envelope import SourceCoverage, SourceState
from server.core.ttl_cache import TtlCache
from server.knowledge.app import served_counts
from server.knowledge.app.namespace_reads import NamespaceReads
from server.knowledge.app.sync_health import health_rows
from server.knowledge.domain.source_passes import counts_shown
from server.knowledge.domain.sources import NAMESPACE_ACCESS, KnowledgeSource
from server.knowledge.store import decision_mining as mining_store
from server.knowledge.store import sources as store
from server.observability import degradations
from server.settings import settings

if TYPE_CHECKING:
    from server.knowledge.app.source_filter import SourceSelection

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class SourcesUnread:
    """The source states could not be read."""

    error: BaseException


class SourcesOverBound(RuntimeError):
    """One read found more active sources than it may return."""

    def __init__(self) -> None:
        super().__init__("active sources over the read's bound")


# What `coverage_sources` answers.
Sources = list[SourceCoverage] | SourcesUnread


@dataclass(frozen=True, slots=True)
class _Listed:
    """A source of a namespace as it was judged when read: what the listing filter
    compares and what the coverage lists."""

    source_id: str
    # Shown to every reader of its namespace; else listed only to a request that
    # searches its mirror.
    shown_to_all: bool
    # Its counts over every document may be shown (`counts_shown`): its queue is counted.
    counted: bool
    name: str
    kind: str
    state: SourceState
    last_synced_at: datetime | None
    lag_bound_s: int | None


@dataclass(frozen=True, slots=True)
class _Counted:
    """The documents of a namespace's sources queued for a daily mining budget, by source
    id (a source with none left out), and when their count started (`time.monotonic()`)."""

    at: float
    queued: Mapping[str, int]


# What one read answers: the judged sources of each namespace it read.
_Read = dict[str, tuple[_Listed, ...]]

_cache: TtlCache[tuple[str, str], tuple[_Listed, ...]] = TtlCache(
    lambda: float(settings.runtime_overrides_refresh_seconds),
    name="knowledge.coverage_sources",
    maxsize=10_000,
)
# The query tag of the reads, followed by the id of the request that started them.
_TAG = "knowledge.coverage_sources"
_reads = NamespaceReads(_cache, name=_TAG)
# The namespace sets whose read found more than `SOURCE_READ_ROWS` sources, kept as long
# as a namespace's sources, so a search that would send the same read answers unread
# without it. Keyed by the set read: one of its namespaces alone may be under the bound.
_over_bound: TtlCache[tuple[str, frozenset[str]], bool] = TtlCache(
    lambda: float(settings.runtime_overrides_refresh_seconds),
    name="knowledge.coverage_sources_over_bound",
    maxsize=1_000,
)
# not a setting: the decision mining worker's interval, since its passes alone change what
# is queued: a count younger than it is listed as it is
_RECOUNT_S = 120.0
# not a setting: how long a count is listed when no states read counted again, so a
# namespace searched now and then lists one while its next count runs
_QUEUED_KEPT_S = 10 * _RECOUNT_S
# Each namespace's last count of its sources' queued documents.
_queued: TtlCache[tuple[str, str], _Counted] = TtlCache(
    _QUEUED_KEPT_S, name="knowledge.coverage_mining_queued", maxsize=10_000
)
_counting = TaskSet()  # the counts no read waits for
# Sources one read returns; a read that finds more is a failed read.
SOURCE_READ_ROWS = 10_000  # not a setting: a bound on one statement
# How long a search that answered waits for the source states read beside it.
GRACE_S = 0.1  # not a setting: what a slow state read may add to a search


def forget(org: str, namespace: str) -> None:
    """Drop the namespace's judged sources, and keep nothing of a read of them in flight:
    the next search reads the store."""
    _reads.forget(org, namespace)


def reset() -> None:
    """Tests only."""
    _reads.clear()
    _queued.clear()


async def beside[T](
    work: Awaitable[T],
    org: str,
    namespaces: Sequence[str],
    *,
    mirrors: Mapping[tuple[str, str], str] | None = None,
    selection: SourceSelection | None = None,
    left: Callable[[], float] | None = None,
) -> tuple[T, Sources]:
    """What `work` answers and the `coverage_sources` of `namespaces`, read while it
    runs. Once `work` answers, the read has `GRACE_S` more, and no more than what
    `left()` gives, the seconds left before the caller's deadline; past that the search
    answers `SourcesUnread`, so the states add at most that to a search, never cost it
    its answer, and the read runs on to fill the cache for the next one. `work` raising
    stops the wait, not the read."""
    sources = asyncio.ensure_future(
        coverage_sources(org, namespaces, mirrors=mirrors, selection=selection)
    )
    try:
        found = await work
        grace = GRACE_S if left is None else max(0.0, min(GRACE_S, left()))
        try:
            return found, await asyncio.wait_for(sources, grace)
        except TimeoutError as e:
            return found, _unread(e)
    finally:
        if not sources.done():
            sources.cancel()
            with suppress(asyncio.CancelledError):
                await sources


async def coverage_sources(
    org: str,
    namespaces: Sequence[str],
    *,
    mirrors: Mapping[tuple[str, str], str] | None = None,
    selection: SourceSelection | None = None,
) -> Sources:
    """The active sources of `namespaces` with their sync states, those that are not
    current first, then by name. `mirrors` is the request's discovery scope
    (`{(mirror, source id): namespace}`): a mirrored source is listed only when it is
    there. Under a source filter (`selection`) only the selected sources are listed: no
    other could serve a hit, so its state does not judge the answer. Never raises: a
    failed read answers `SourcesUnread` and is noted `coverage_sources_unread`. A source
    whose counts every reader may see lists the documents queued for its mining budget as
    this process last counted them (`_queued_in`), to a caller whose label scope keeps
    every row of its namespace (`_queued_shown`); a scope that cannot be read lists none
    and is noted `label_scope_unread`. A source whose copies are in a mirror lists none."""
    asked = _asked(namespaces)
    try:
        found = await _judged(org, asked)
    except Exception as e:  # noqa: BLE001 — unread source states leave the leg partial, never fail the read
        return _unread(e)
    searched = {(namespace, source) for (_mirror, source), namespace in (mirrors or {}).items()}
    selected = None if selection is None else {s.source_id for s in selection.sources}
    queued = {ns: _queued_in(org, ns) for ns in asked if found[ns]}
    shown = await _queued_shown(org, asked, found)
    listed = [
        SourceCoverage(
            name=src.name,
            kind=src.kind,
            state=src.state,
            last_synced_at=src.last_synced_at,
            lag_bound_s=src.lag_bound_s,
            mining_queued=queued[namespace].get(src.source_id) if namespace in shown else None,
        )
        for namespace in asked
        for src in found[namespace]
        if (selected is None or src.source_id in selected)
        and (src.shown_to_all or (namespace, src.source_id) in searched)
    ]
    listed.sort(key=lambda s: (s.state == "current", s.name))
    return listed


async def live_sources(
    org: str, namespaces: Sequence[str], *, kinds: Collection[str] = ()
) -> dict[tuple[str, str], str]:
    """`{(namespace, name): source id}` of the active sources of `namespaces`, those of
    `kinds` alone when it names any, from the read `coverage_sources` makes and keeps.
    Raises what that read raised: `SourcesOverBound` past `SOURCE_READ_ROWS` sources."""
    asked = _asked(namespaces)
    found = await _judged(org, asked)
    return {
        (ns, src.name): src.source_id
        for ns in asked
        for src in found[ns]
        if not kinds or src.kind in kinds
    }


def _asked(namespaces: Sequence[str]) -> list[str]:
    """`namespaces` once each, the mirrors and code stores aside: none holds a source."""
    return [ns for ns in dict.fromkeys(namespaces) if not is_reserved_name(ns)]


async def _judged(org: str, namespaces: list[str]) -> _Read:
    """The judged sources of `namespaces`: kept, in flight, or read now under the
    request's tag."""
    request_id = request_id_var.get()
    tag = f"{_TAG} {request_id}" if request_id else _TAG
    return await _reads.get(org, namespaces, lambda org, missed: _shared_read(org, missed, tag))


def _unread(error: BaseException) -> SourcesUnread:
    """`error` as `SourcesUnread`, noted `coverage_sources_unread`. The read that failed
    logs its error once (`_shared_read`), however many searches waited for it; a search
    that stopped waiting is no failure to log."""
    degradations.partial("knowledge", "coverage_sources_unread", error)
    return SourcesUnread(error)


async def _shared_read(org: str, namespaces: list[str], tag: str) -> _Read:
    """`_read` under `tag`, charged to the org and counted under its key in the pools'
    tenant reserve, its failure logged: once a read, whether a search waited for it or not.
    A set of namespaces kept over the bound is not read again, and logs nothing more."""
    if _over_bound.get((org, frozenset(namespaces))):
        raise SourcesOverBound()
    set_query_tag(tag)
    set_org_keys(org)
    try:
        return await _read(org, namespaces)
    except Exception as e:
        log.warning("coverage sources unread for org %s: %s", log_value(org), error_summary(e))
        raise


async def _read(org: str, namespaces: list[str]) -> _Read:
    """Read the active sources of `namespaces`, then their states, and judge each source:
    a statement for the names one parameter carries, then the other. Their documents
    queued for a mining budget are counted again in the background where a count is due
    (`_recount`). Raises `SourcesOverBound` past `SOURCE_READ_ROWS` sources, and keeps
    that for the set read."""
    began = time.monotonic()
    sources = await store.coverage_sources_in(org, namespaces, limit=SOURCE_READ_ROWS + 1)
    if len(sources) > SOURCE_READ_ROWS:
        _over_bound.put((org, frozenset(namespaces)), True, started=began)
        raise SourcesOverBound()
    states: dict[tuple[str, str], dict[str, str]] = {}
    if sources:
        _recount(org, sources)
        states = await store.read_states_of(
            org, {(src.namespace, src.name): src.source_id for src in sources}
        )
    # No budget pause: a search never reads the budget store.
    healths = health_rows(sources, states, {}, utc_now())
    judged: dict[str, list[_Listed]] = {ns: [] for ns in namespaces}
    for src in sources:
        health = healths[src.source_id]
        judged[src.namespace].append(
            _Listed(
                source_id=src.source_id,
                shown_to_all=src.access == NAMESPACE_ACCESS,
                counted=counts_shown(src),
                name=src.name,
                kind=src.kind,
                state=health.state,
                last_synced_at=health.last_synced_at,
                lag_bound_s=health.lag_bound_s,
            )
        )
    return {namespace: tuple(listed) for namespace, listed in judged.items()}


async def _queued_shown(org: str, asked: list[str], found: _Read) -> frozenset[str]:
    """Those of `asked` whose sources' queued counts the request's caller is listed: where
    its label scope keeps every row of the namespace and of its derived shadow
    (`served_counts.counted_namespaces`), as `knowledge.source.list` decides a source's
    mining counts, since a count covers every document, one a lapsed removal entry or a
    label set hides from the caller included. Decided over every namespace asked whenever
    one holds a source whose queue is counted, whether or not a count is held, so whether
    the scope is read follows the registered sources of the namespaces asked, before a
    source filter (`selection`) narrows them, and never what is queued; none otherwise,
    reading no scope. A scope that cannot be read lists none, noted in `degraded`."""
    if not any(src.counted for namespace in asked for src in found[namespace]):
        return frozenset()
    return await served_counts.counted_namespaces(org, asked, op="knowledge")


def _queued_in(org: str, namespace: str) -> Mapping[str, int]:
    """The documents of `namespace`'s sources queued for a mining budget, by source id, as
    this process last counted them: none before a first count lands. Nothing is noted
    then: the count is a figure beside each source, not a part of what the search read."""
    kept = _queued.get((org, namespace))
    return {} if kept is None else kept.queued


def _recount(org: str, sources: Sequence[KnowledgeSource]) -> None:
    """Count again in the background the queued documents of the sources of `sources`
    whose counts every reader of their namespace may see (`counts_shown`), of each
    namespace whose count is `_RECOUNT_S` old, or that has none: what one read starts, the
    next lists. A mirrored source is not counted: its count covers every copy, and each
    copy is read only by the people its own list admits."""
    shown = [src for src in sources if counts_shown(src)]
    now = time.monotonic()
    due = {
        namespace
        for namespace in {src.namespace for src in shown}
        if (kept := _queued.get((org, namespace))) is None or now - kept.at >= _RECOUNT_S
    }
    if due:
        counted = [src for src in shown if src.namespace in due]
        _counting.spawn(_count_queued(org, counted), name=f"{_TAG}.mining_queued")


async def _count_queued(org: str, sources: Sequence[KnowledgeSource]) -> None:
    """Keep the documents of `sources`, every active source of their namespaces whose
    counts every reader there may see, queued for a mining budget, by namespace: one
    statement for a form field's worth of sources.
    A count that fails keeps nothing, logged: the count before is listed until it expires,
    and the next states read counts again."""
    began = time.monotonic()
    try:
        counted = await mining_store.queued_counts(org, [src.source_id for src in sources])
    except Exception as e:  # noqa: BLE001 — a failed count leaves the one before listed
        log.warning(
            "coverage mining counts unread for org %s: %s", log_value(org), error_summary(e)
        )
        return
    kept: dict[str, dict[str, int]] = {src.namespace: {} for src in sources}
    for src in sources:
        if n := counted.get(src.source_id):
            kept[src.namespace][src.source_id] = n
    for namespace, queued in kept.items():
        _queued.put((org, namespace), _Counted(began, queued), started=began)

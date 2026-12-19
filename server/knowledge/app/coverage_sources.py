"""The sources a read drew on and how current each one's copy is, for its coverage.

Each namespace's active sources and their stored sync states are read together, each
source is judged once (`coverage_state.source_state`, with the sync intervals as they
are then), and the judged sources are kept by this process for
`runtime_overrides_refresh_seconds` (`_cache`, keyed by org and namespace), so a warm
search reads nothing; a namespace with no source keeps an empty entry. The read fills the
cache for every search: it runs on its own (`_fill`), one at a time per namespace, and a
search that stops waiting for it leaves it running. A search whose read fails or finds
more than `SOURCE_READ_ROWS` sources, or that answered `GRACE_S` before the read did,
answers `SourcesUnread`: the caller then reports its documents leg partly searched
(`sources_unread`), never a source as current. A failed read is logged once, and a read
past the bound is kept as long as a listing for the namespaces it read (`_over_bound`),
so the searches that would send it again answer unread without it.

A source shown to every reader of its namespace is listed under its name. A mirrored
source is listed when the request searches its mirror (`ReadPlan.discovery_sources`):
for every viewer of the namespace a shared source's, for its owner alone a worker
source's, and a connected or crawled source's while its owner's or operator's authority
holds. The listing is per source, as `knowledge.source.list` names every source of the
namespace: a viewer whose access list admits none of a mirrored source's copies is still
told the source's state, since its mirror was searched for them and the answer's
completeness rests on it.
"""

from __future__ import annotations

import asyncio
import functools
import logging
import time
from collections.abc import Awaitable, Mapping, Sequence
from contextlib import suppress
from dataclasses import dataclass
from datetime import datetime

from server.auth.context import org_quota_key
from server.core.background import detached_task
from server.core.ch import set_query_tag, set_quota_key
from server.core.datetimes import utc_now
from server.core.error_summary import error_summary
from server.core.logging_config import log_value, request_id_var
from server.core.naming import is_reserved_name
from server.core.read_envelope import SourceCoverage, SourceState
from server.core.ttl_cache import TtlCache
from server.knowledge.domain.coverage_state import source_state
from server.knowledge.domain.sources import NAMESPACE_ACCESS, json_object
from server.knowledge.store import sources as store
from server.observability import degradations
from server.settings import settings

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
    name: str
    kind: str
    state: SourceState
    last_synced_at: datetime | None
    lag_bound_s: int | None


# What one read answers: the judged sources of each namespace it read.
_Read = dict[str, tuple[_Listed, ...]]

_cache: TtlCache[tuple[str, str], tuple[_Listed, ...]] = TtlCache(
    lambda: float(settings.runtime_overrides_refresh_seconds),
    name="knowledge.coverage_sources",
    maxsize=10_000,
)
# The namespace sets whose read found more than `SOURCE_READ_ROWS` sources, kept as long
# as a namespace's sources, so a search that would send the same read answers unread
# without it. Keyed by the set read: one of its namespaces alone may be under the bound.
_over_bound: TtlCache[tuple[str, frozenset[str]], bool] = TtlCache(
    lambda: float(settings.runtime_overrides_refresh_seconds),
    name="knowledge.coverage_sources_over_bound",
    maxsize=1_000,
)
# The reads in flight, each under every (org, namespace) it reads, so a search that
# misses the cache joins the read already running for a namespace.
_filling: dict[tuple[str, str], asyncio.Task[_Read]] = {}
# The query tag of the reads, followed by the id of the request that started them.
_TAG = "knowledge.coverage_sources"
# Sources one read returns; a read that finds more is a failed read.
SOURCE_READ_ROWS = 10_000  # not a setting: a bound on one statement
# How long a search that answered waits for the source states read beside it.
GRACE_S = 0.1  # not a setting: what a slow state read may add to a search


async def beside[T](
    work: Awaitable[T],
    org: str,
    namespaces: Sequence[str],
    *,
    mirrors: Mapping[tuple[str, str], str] | None = None,
) -> tuple[T, Sources]:
    """What `work` answers and the `coverage_sources` of `namespaces`, read while it
    runs. Once `work` answers, the read has `GRACE_S` more; past that the search answers
    `SourcesUnread`, so the states add at most that to a search, and the read runs on to
    fill the cache for the next one. `work` raising stops the wait, not the read."""
    sources = asyncio.ensure_future(coverage_sources(org, namespaces, mirrors=mirrors))
    try:
        found = await work
        try:
            return found, await asyncio.wait_for(sources, GRACE_S)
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
) -> Sources:
    """The active sources of `namespaces` with their sync states, those that are not
    current first, then by name. `mirrors` is the request's discovery scope
    (`{(mirror, source id): namespace}`): a mirrored source is listed only when it is
    there. Never raises: a failed read answers `SourcesUnread` and is noted
    `coverage_sources_unread`."""
    try:
        cached = await _cached(org, namespaces)
    except Exception as e:  # noqa: BLE001 — unread source states leave the leg partial, never fail the read
        return _unread(e)
    searched = {(namespace, source) for (_mirror, source), namespace in (mirrors or {}).items()}
    listed = [
        SourceCoverage(
            name=src.name,
            kind=src.kind,
            state=src.state,
            last_synced_at=src.last_synced_at,
            lag_bound_s=src.lag_bound_s,
        )
        for namespace, src in cached
        if src.shown_to_all or (namespace, src.source_id) in searched
    ]
    listed.sort(key=lambda s: (s.state == "current", s.name))
    return listed


def _unread(error: BaseException) -> SourcesUnread:
    """`error` as `SourcesUnread`, noted `coverage_sources_unread`. The read that failed
    logs its error once (`_filled`), however many searches waited for it; a search that
    stopped waiting is no failure to log."""
    degradations.partial("knowledge", "coverage_sources_unread", error)
    return SourcesUnread(error)


async def _cached(org: str, namespaces: Sequence[str]) -> list[tuple[str, _Listed]]:
    """The judged sources of `namespaces`, each with its namespace, from this process's
    cache; a namespace it misses is taken from the read in flight for it, and those
    with none are read in one more. A reserved name holds no source."""
    asked = [ns for ns in dict.fromkeys(namespaces) if not is_reserved_name(ns)]
    found: dict[str, tuple[_Listed, ...]] = {}
    reads: set[asyncio.Task[_Read]] = set()
    missed: list[str] = []
    for namespace in asked:
        if (kept := _cache.get((org, namespace))) is not None:
            found[namespace] = kept
        elif (task := _filling.get((org, namespace))) is not None:
            reads.add(task)
        else:
            missed.append(namespace)
    if missed:
        if _over_bound.get((org, frozenset(missed))):
            raise SourcesOverBound()
        reads.add(_fill(org, missed))
    for task in reads:
        # Shielded: a search that stops waiting leaves the read to fill the cache.
        found |= await asyncio.shield(task)
    return [(namespace, src) for namespace in asked for src in found[namespace]]


def _fill(org: str, namespaces: list[str]) -> asyncio.Task[_Read]:
    """The read of `namespaces`, started now and registered under each of them before
    any await, so a search that misses them meanwhile joins it. Its answer is every
    search's, so it starts with no request's context (`detached_task`), its statements
    are charged to the org and tagged with the id of the request that started it."""
    request_id = request_id_var.get()
    tag = f"{_TAG} {request_id}" if request_id else _TAG
    task = detached_task(_shared_read(org, namespaces, tag), name=_TAG)
    for namespace in namespaces:
        _filling[(org, namespace)] = task
    task.add_done_callback(functools.partial(_filled, org, namespaces))
    return task


async def _shared_read(org: str, namespaces: list[str], tag: str) -> _Read:
    """`_read` under `tag`, charged to the org."""
    set_query_tag(tag)
    set_quota_key(org_quota_key(org))
    return await _read(org, namespaces)


def _filled(org: str, namespaces: list[str], task: asyncio.Task[_Read]) -> None:
    """Take the finished `task` off the reads in flight, under the namespaces it still
    holds, and log its failure: once a read, whether a search waited for it or not."""
    for namespace in namespaces:
        if _filling.get((org, namespace)) is task:
            del _filling[(org, namespace)]
    if not task.cancelled() and (error := task.exception()) is not None:
        log.warning("coverage sources unread for org %s: %s", log_value(org), error_summary(error))


async def _read(org: str, namespaces: list[str]) -> _Read:
    """Read the active sources of `namespaces` and their states, judge each source, and
    keep each namespace's: two statements for the names one parameter carries. Raises
    `SourcesOverBound` past `SOURCE_READ_ROWS` sources, and keeps that for the set read."""
    began = time.monotonic()
    sources = await store.coverage_sources_in(org, namespaces, limit=SOURCE_READ_ROWS + 1)
    if len(sources) > SOURCE_READ_ROWS:
        _over_bound.put((org, frozenset(namespaces)), True, started=began)
        raise SourcesOverBound()
    states = (
        await store.read_states_of(
            org, {(src.namespace, src.name): src.source_id for src in sources}
        )
        if sources
        else {}
    )
    now = utc_now()
    sync_interval_s = int(settings.knowledge_source_sync_interval_seconds)
    judged: dict[str, list[_Listed]] = {ns: [] for ns in namespaces}
    for src in sources:
        state = states.get((src.namespace, src.name))
        # A stored state that is no JSON object, or an empty one, says nothing: unread.
        detail = json_object(state["detail"]) if state else {}
        found_state, last_synced_at, lag_bound_s = source_state(
            src, detail or None, now=now, sync_interval_s=sync_interval_s
        )
        judged[src.namespace].append(
            _Listed(
                source_id=src.source_id,
                shown_to_all=src.access == NAMESPACE_ACCESS,
                name=src.name,
                kind=src.kind,
                state=found_state,
                last_synced_at=last_synced_at,
                lag_bound_s=lag_bound_s,
            )
        )
    kept = {namespace: tuple(listed) for namespace, listed in judged.items()}
    for namespace, listed in kept.items():
        _cache.put((org, namespace), listed, started=began)
    return kept

"""The sources a read drew on and how current each one's copy is, for its coverage.

Each namespace's active sources and their stored sync states are read together, each
source is judged once (`coverage_state.source_state`, with the sync interval as it is
then), and the judged sources are kept by this process for
`runtime_overrides_refresh_seconds` (`_cache`, keyed by org and namespace), so a warm
search reads nothing; a namespace with no source keeps an empty entry. A read that fails,
finds more than `SOURCE_READ_ROWS` sources or is still running `GRACE_S` after the search
it runs beside keeps nothing and answers `SourcesUnread`: the caller then reports its
documents leg partly searched (`sources_unread`), never a source as current.

A source shown to every reader of its namespace is listed under its name. A mirrored
source is listed only when the request's source access holds a listing of it
(`ReadPlan.discovery_sources`), so a caller is never told of a source whose copies it
cannot read.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Awaitable, Mapping, Sequence
from contextlib import suppress
from dataclasses import dataclass
from datetime import datetime

from server.core.ch import query_tag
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


# What `coverage_sources` answers.
Sources = list[SourceCoverage] | SourcesUnread


@dataclass(frozen=True, slots=True)
class _Listed:
    """A source of a namespace as it was judged when read: what the readability filter
    compares and what the coverage lists."""

    source_id: str
    # Shown to every reader of its namespace; else listed only to a caller whose source
    # access holds a listing of it.
    shown_to_all: bool
    name: str
    kind: str
    state: SourceState
    last_synced_at: datetime | None
    lag_bound_s: int | None


_cache: TtlCache[tuple[str, str], tuple[_Listed, ...]] = TtlCache(
    lambda: float(settings.runtime_overrides_refresh_seconds),
    name="knowledge.coverage_sources",
    maxsize=10_000,
)
# The query tag of the reads, followed by the request's id.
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
    runs. Once `work` answers, the read has `GRACE_S` more; a read still running then is
    stopped and answers `SourcesUnread`, so the states add at most that to a search.
    `work` raising stops the read."""
    sources = asyncio.ensure_future(coverage_sources(org, namespaces, mirrors=mirrors))
    try:
        found = await work
        try:
            return found, await asyncio.wait_for(sources, GRACE_S)
        except TimeoutError as e:
            return found, _unread(org, e)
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
        return _unread(org, e)
    readable = {(namespace, source) for (_mirror, source), namespace in (mirrors or {}).items()}
    listed = [
        SourceCoverage(
            name=src.name,
            kind=src.kind,
            state=src.state,
            last_synced_at=src.last_synced_at,
            lag_bound_s=src.lag_bound_s,
        )
        for namespace, src in cached
        if src.shown_to_all or (namespace, src.source_id) in readable
    ]
    listed.sort(key=lambda s: (s.state == "current", s.name))
    return listed


def _unread(org: str, error: BaseException) -> SourcesUnread:
    """`error` as `SourcesUnread`, logged and noted `coverage_sources_unread`."""
    log.warning("coverage sources unread for org %s: %s", log_value(org), error_summary(error))
    degradations.partial("knowledge", "coverage_sources_unread", error)
    return SourcesUnread(error)


async def _cached(org: str, namespaces: Sequence[str]) -> list[tuple[str, _Listed]]:
    """The judged sources of `namespaces`, each with its namespace, from this process's
    cache; the namespaces it misses are read in one pass. A reserved name holds no
    source."""
    asked = [ns for ns in dict.fromkeys(namespaces) if not is_reserved_name(ns)]
    found: dict[str, tuple[_Listed, ...]] = {}
    missed: list[str] = []
    for namespace in asked:
        kept = _cache.get((org, namespace))
        if kept is None:
            missed.append(namespace)
        else:
            found[namespace] = kept
    if missed:
        found |= await _read(org, missed)
    return [(namespace, src) for namespace in asked for src in found[namespace]]


async def _read(org: str, namespaces: list[str]) -> dict[str, tuple[_Listed, ...]]:
    """Read the active sources of `namespaces` and their states, judge each source, and
    keep each namespace's: two statements for the names one parameter carries, tagged
    with the request id, as the request's own statements are. Raises
    `SourcesOverBound` past `SOURCE_READ_ROWS` sources."""
    began = time.monotonic()
    request_id = request_id_var.get()
    with query_tag(f"{_TAG} {request_id}" if request_id else _TAG):
        sources = await store.coverage_sources_in(org, namespaces, limit=SOURCE_READ_ROWS + 1)
        if len(sources) > SOURCE_READ_ROWS:
            raise SourcesOverBound("active sources over the read's bound")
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
        found = source_state(src, detail or None, now=now, sync_interval_s=sync_interval_s)
        shown_to_all = src.access == NAMESPACE_ACCESS
        judged[src.namespace].append(
            _Listed(src.source_id, shown_to_all, src.name, src.kind, *found)
        )
    kept = {namespace: tuple(listed) for namespace, listed in judged.items()}
    for namespace, listed in kept.items():
        _cache.put((org, namespace), listed, started=began)
    return kept

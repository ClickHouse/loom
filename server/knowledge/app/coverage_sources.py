"""The sources a read drew on and how current each one's copy is, for its coverage.

Each namespace's active sources and their stored sync states are read together and kept
by this process for `runtime_overrides_refresh_seconds` (`_cache`, keyed by org and
namespace), so a warm search reads nothing; a namespace with no source keeps an empty
entry. The states are judged on every call (`coverage_state.source_state`), so a changed
interval applies at once. A read that fails keeps nothing and answers `SourcesUnread`:
the caller then reports its documents leg partly searched (`sources_unread`), never a
source as current.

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

from server.core.ch import query_tag
from server.core.datetimes import utc_now
from server.core.error_summary import error_summary
from server.core.logging_config import log_value
from server.core.naming import is_reserved_name
from server.core.read_envelope import SourceCoverage
from server.core.ttl_cache import TtlCache
from server.knowledge.domain.coverage_state import source_state
from server.knowledge.domain.sources import NAMESPACE_ACCESS, KnowledgeSource
from server.knowledge.store import sources as store
from server.observability import degradations
from server.settings import settings

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class SourcesUnread:
    """The source states could not be read."""

    error: BaseException


# What `coverage_sources` answers.
Sources = list[SourceCoverage] | SourcesUnread

# Each source of a namespace with its stored sync state, None for a source with none.
_Held = tuple[tuple[KnowledgeSource, str | None], ...]
_cache: TtlCache[tuple[str, str], _Held] = TtlCache(
    lambda: float(settings.runtime_overrides_refresh_seconds),
    name="knowledge.coverage_sources",
    maxsize=10_000,
)


async def beside[T](
    work: Awaitable[T],
    org: str,
    namespaces: Sequence[str],
    *,
    mirrors: Mapping[tuple[str, str], str] | None = None,
) -> tuple[T, Sources]:
    """What `work` answers and the `coverage_sources` of `namespaces`, read while it
    runs, so the states add no wait after a search. `work` raising stops the read."""
    sources = asyncio.ensure_future(coverage_sources(org, namespaces, mirrors=mirrors))
    try:
        found = await work
        return found, await sources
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
        held = await _held(org, namespaces)
    except Exception as e:  # noqa: BLE001 — unread source states leave the leg partial, never fail the read
        log.warning("coverage sources unread for org %s: %s", log_value(org), error_summary(e))
        degradations.partial("knowledge", "coverage_sources_unread", e)
        return SourcesUnread(e)
    readable = {(namespace, source) for (_mirror, source), namespace in (mirrors or {}).items()}
    now = utc_now()
    sync_interval_s = int(settings.knowledge_source_sync_interval_seconds)
    listed = [
        source_state(src, detail, now=now, sync_interval_s=sync_interval_s)
        for src, detail in held
        if src.access == NAMESPACE_ACCESS or (src.namespace, src.source_id) in readable
    ]
    listed.sort(key=lambda s: (s.state == "current", s.name))
    return listed


async def _held(org: str, namespaces: Sequence[str]) -> list[tuple[KnowledgeSource, str | None]]:
    """The sources of `namespaces` and their states, from this process's cache; the
    namespaces it misses are read in one pass. A reserved name holds no source."""
    asked = [ns for ns in dict.fromkeys(namespaces) if not is_reserved_name(ns)]
    found: dict[str, _Held] = {}
    missed: list[str] = []
    for namespace in asked:
        kept = _cache.get((org, namespace))
        if kept is None:
            missed.append(namespace)
        else:
            found[namespace] = kept
    if missed:
        found |= await _read(org, missed)
    return [pair for namespace in asked for pair in found[namespace]]


async def _read(org: str, namespaces: list[str]) -> dict[str, _Held]:
    """Read the active sources of `namespaces` and their states, and keep each
    namespace's: two statements whatever the count of namespaces."""
    began = time.monotonic()
    with query_tag("knowledge.coverage_sources"):
        sources = await store.active_sources_in(org, namespaces)
        states = (
            await store.read_states_of(
                org, {(src.namespace, src.name): src.source_id for src in sources}
            )
            if sources
            else {}
        )
    rows: dict[str, list[tuple[KnowledgeSource, str | None]]] = {ns: [] for ns in namespaces}
    for src in sources:
        state = states.get((src.namespace, src.name))
        rows.setdefault(src.namespace, []).append((src, state["detail"] if state else None))
    held = {namespace: tuple(pairs) for namespace, pairs in rows.items()}
    for namespace, pairs in held.items():
        _cache.put((org, namespace), pairs, started=began)
    return held

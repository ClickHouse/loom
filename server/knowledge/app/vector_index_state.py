"""The state of an org's document vector indexes, one statement per org, cached.

A write asks which of its namespaces take an index row, on every chunk batch, so the
answer is the org's state rows read once and kept `STATE_CACHE_SECONDS`, with the set
of namespaces whose method is `hnsw` computed at that read. An org that has such a
namespace also keeps the width the table's index is declared for: only vectors of that
width get an index row. Fail closed: an org whose state cannot be read has no index,
so a writer writes no index row. The state is rows in ClickHouse; a process that loses
its cache reads them again.

Two processes whose caches differ in age disagree for at most one cache period about a
namespace whose method changed. A chunk written inside that period plus a write's time
limit can lack its index row, so an index is whole only once the chunks of that window
have been copied into it; an index row written after the method was turned off is
dropped with the partition.

A search asks more of an org that has such a namespace: each namespace's state with
its ages by ClickHouse's clock, and the age of the newest beat of a process below the
state table's migration (`verified_states`), kept as long. The beat is the
deployment's, so one read of it serves every org. Fail closed here too: a search that
cannot read them reads no index.

`request_reset` and `request_reset_every_index` are the writers of the `reset` slot.

With `knowledge_vector_index_max_namespaces_per_org` at 0 the index is turned off for
the deployment: every org reads as having no indexed namespace (`disabled`).
"""

from __future__ import annotations

import json
import logging
import time
from collections.abc import Sequence
from contextlib import nullcontext
from typing import Any, NamedTuple

from server.core import instances
from server.core.ch import own_write_reads
from server.core.error_summary import error_summary
from server.core.logging_config import log_value
from server.core.repo_base import _CHClient
from server.knowledge.domain import vector_index
from server.knowledge.store import vector_index as vector_index_repo
from server.settings import settings

log = logging.getLogger(__name__)


class _State(NamedTuple):
    """What one read of an org's state holds."""

    rows: list[dict[str, Any]]
    indexed: frozenset[str]  # the namespaces whose method is `hnsw`
    width: int  # the declared index's vector width; 0 with no such namespace or index


class Verified(NamedTuple):
    """What a search reads of an org's indexes, as one read found them."""

    states: dict[str, vector_index.IndexState]  # by namespace
    # Milliseconds since the newest beat of a process below the migration, as the read
    # of the fleet before this one found it.
    below_age_ms: int
    read_at: float  # this process's monotonic clock, before the read began

    def indexed(self, namespace: str) -> bool:
        """Whether the namespace's method is `hnsw`."""
        state = self.states.get(namespace)
        return state is not None and state.method == vector_index.HNSW

    def refusal(self, namespace: str, *, model: str, width: int) -> str:
        """Why a search of `model` at `width` may not read the index of a namespace
        whose method is `hnsw` now; '' when it may (`IndexState.refusal`)."""
        return self.states[namespace].refusal(
            model=model,
            width=width,
            below_age_ms=self.below_age_ms,
            later_ms=int((time.monotonic() - self.read_at) * 1000),
        )


_cache: dict[str, tuple[float, _State]] = {}
# The fleet's newest beat below the migration, with when this process read it, and the
# state of each org read beside it.
_fleet: tuple[float, int] | None = None
_verified: dict[str, Verified] = {}


def reset_cache() -> None:
    """Tests only."""
    global _fleet
    _cache.clear()
    _fleet = None
    _verified.clear()


def forget(org: str) -> None:
    """Drop what this process holds of the org's state: the process that changed a
    namespace's method reads the change at its next write and search, every other one
    within the cache period."""
    _cache.pop(org, None)
    _verified.pop(org, None)


async def _state(org: str, *, fresh: bool = False) -> _State | None:
    """The org's state, from the cache unless `fresh`; None when it cannot be read."""
    now = time.monotonic()
    hit = _cache.get(org)
    if not fresh and hit is not None and hit[0] > now:
        return hit[1]
    from server.core.ch import get_client

    if getattr(get_client(), "_client", "absent") is None:
        return None  # no connection yet: as unreadable as a failed read
    try:
        # A fresh read is of rows another replica may just have written or deleted.
        with own_write_reads() if fresh else nullcontext():
            rows = await vector_index_repo.read_state(org)
        indexed = vector_index.indexed_namespaces(rows)
        width = await vector_index_repo.declared_width() if indexed else 0
    except Exception as e:  # noqa: BLE001 — an unreadable state is "no index", never an error
        log.warning(
            "vector index state unreadable for org %s; no index: %s",
            log_value(org),
            error_summary(e),
        )
        return None
    state = _State(rows, indexed, width)
    _cache[org] = (now + vector_index.STATE_CACHE_SECONDS, state)
    return state


async def state_rows(org: str, *, fresh: bool = False) -> list[dict[str, Any]] | None:
    """The newest row of every slot of `org`'s namespaces; None when they cannot be
    read, which no caller may take for a state that turns an index on. `fresh` reads
    them now, for a caller that acts on a namespace having no index."""
    state = await _state(org, fresh=fresh)
    return None if state is None else state.rows


def disabled() -> bool:
    """Whether the index is turned off for the deployment
    (`knowledge_vector_index_max_namespaces_per_org` is 0). No writer then writes an
    index row and no search reads an index, whatever a `method` row says, and the
    index build drops every partition."""
    return settings.knowledge_vector_index_max_namespaces_per_org == 0


async def indexed_namespaces(org: str) -> frozenset[str]:
    """The namespaces of `org` whose method is `hnsw`; none when the state is
    unreadable or the index is turned off for the deployment."""
    if disabled():
        return frozenset()
    state = await _state(org)
    return frozenset() if state is None else state.indexed


async def index_width(org: str) -> int:
    """The vector width an index row of `org` must have: the width the table's index
    is declared for. 0, which no vector has, when the state is unreadable, the table
    holds no index, no namespace of the org has one or the index is turned off for the
    deployment."""
    if disabled():
        return 0
    state = await _state(org)
    return 0 if state is None else state.width


async def verified_states(org: str) -> Verified | None:
    """The state of the org's indexes for a search; None when the state or the fleet
    cannot be read, which no caller may take for an index it may read. The fleet's
    beat is one value for the deployment: it is read once for every org and kept
    `STATE_CACHE_SECONDS`, and each org's state is read once beside it and dropped with
    it, so no search decides on a state or a beat older than that period. The beat is
    read first and passed as it was read: its age is then the smaller beside a row's
    by the time between the two reads, so that time never makes a row look newer than
    the beat. Each read is timed from before it began, and the state is read with
    sequential consistency: a row written on another replica before the read is in it,
    which is what a drop that waits `SEARCH_HOLD_SECONDS` after such a row relies on."""
    global _fleet
    from server.core.ch import get_client

    try:
        now = time.monotonic()
        fleet = _fleet
        if fleet is None or now - fleet[0] >= vector_index.STATE_CACHE_SECONDS:
            below_age_ms, _live = await instances.read_below(
                get_client(), vector_index.VECTOR_INDEX_MIGRATION
            )
            fleet = _fleet = (now, below_age_ms)
            _verified.clear()
        hit = _verified.get(org)
        if hit is not None:
            return hit
        now = time.monotonic()
        with own_write_reads():
            states = await vector_index_repo.org_build_states(org)
    except Exception as e:  # noqa: BLE001 — an unreadable state or fleet is "no index to read", never an error
        log.warning(
            "vector index state unreadable for org %s; searches scan: %s",
            log_value(org),
            error_summary(e),
        )
        return None
    found = Verified({s.namespace: s for s in states}, fleet[1], now)
    if _fleet is fleet:  # a search that read the fleet again meanwhile keeps its own
        _verified[org] = found
    return found


async def request_reset(
    org: str,
    namespaces: Sequence[str],
    reason: str,
    *,
    actor: str,
    drop: str = "",
    ch: _CHClient | None = None,
) -> None:
    """Ask for the index of each namespace to be built again from an empty partition.
    `drop` is an erasure's: whether its partition drop is still to come. A namespace
    with no index gets a row all the same: it is read only where a method row is."""
    detail: dict[str, str] = {"reason": reason}
    if drop:
        detail["drop"] = drop
    await vector_index_repo.write_reset(
        org, namespaces, detail=json.dumps(detail, sort_keys=True), actor=actor, ch=ch
    )


async def pending_drops(org: str) -> list[str]:
    """The org's namespaces whose newest reset is an erasure's with its drop to come:
    what a saga that stopped before its second reset left."""
    with own_write_reads():
        return await vector_index_repo.pending_drops(org)


async def fill_wait_seconds(org: str, namespaces: Sequence[str] | None) -> float:
    """How long a partition drop of these namespaces waits, or an erasure's read of
    the org's whole index for None: what is left of a fill statement's time limit
    since the newest fill start their `build` rows hold, by ClickHouse's clock. 0.0
    when no build filled inside the limit."""
    with own_write_reads():
        return await vector_index_repo.fill_wait_seconds(org, namespaces)


async def request_reset_every_index(
    reason: str, *, actor: str, ch: _CHClient | None = None
) -> None:
    """Ask for every index of the deployment to be built again."""
    await vector_index_repo.write_reset_every_index(
        detail=json.dumps({"reason": reason}), actor=actor, ch=ch
    )

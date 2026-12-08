"""The state of an org's document vector indexes, one statement per org, cached.

A write asks which of its namespaces take an index row, on every chunk batch, so the
answer is the org's state rows read once and kept `STATE_CACHE_SECONDS`. Fail closed:
an org whose state cannot be read has no index, so a writer writes no index row. The
state is rows in ClickHouse; a process that loses its cache reads them again.

Two processes whose caches differ in age disagree for at most one cache period about a
namespace whose method changed. A chunk written inside that period plus a write's time
limit can lack its index row, so an index is whole only once the chunks of that window
have been copied into it; an index row written after the method was turned off is
dropped with the partition.

`request_reset` is the one writer of the `reset` slot outside the method's own op.
"""

from __future__ import annotations

import json
import logging
import time
from collections.abc import Sequence
from typing import Any

from server.core.ch import own_write_reads
from server.core.error_summary import error_summary
from server.core.logging_config import log_value
from server.core.repo_base import _CHClient
from server.knowledge.domain import vector_index
from server.knowledge.store import vector_index as vector_index_repo

log = logging.getLogger(__name__)

_cache: dict[str, tuple[float, list[dict[str, Any]]]] = {}


def reset_cache() -> None:
    """Tests only."""
    _cache.clear()


async def state_rows(org: str) -> list[dict[str, Any]] | None:
    """The newest row of every slot of `org`'s namespaces; None when they cannot be
    read, which no caller may take for a state that turns an index on."""
    now = time.monotonic()
    hit = _cache.get(org)
    if hit is not None and hit[0] > now:
        return hit[1]
    from server.core.ch import get_client

    if getattr(get_client(), "_client", "absent") is None:
        return None  # no connection yet: as unreadable as a failed read
    try:
        rows = await vector_index_repo.read_state(org)
    except Exception as e:  # noqa: BLE001 — an unreadable state is "no index", never an error
        log.warning(
            "vector index state unreadable for org %s; no index: %s",
            log_value(org),
            error_summary(e),
        )
        return None
    _cache[org] = (now + vector_index.STATE_CACHE_SECONDS, rows)
    return rows


async def indexed_namespaces(org: str) -> frozenset[str]:
    """The namespaces of `org` whose method is `hnsw`; none when the state is unreadable."""
    return vector_index.indexed_namespaces(await state_rows(org) or ())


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


async def fill_wait_seconds(org: str, namespaces: Sequence[str]) -> float:
    """How long a partition drop of these namespaces waits: what is left of a fill
    statement's time limit since the newest fill start their `build` rows hold, by
    ClickHouse's clock. 0.0 when no build filled inside the limit."""
    with own_write_reads():
        return await vector_index_repo.fill_wait_seconds(org, namespaces)


async def request_reset_every_index(
    reason: str, *, actor: str, ch: _CHClient | None = None
) -> None:
    """Ask for every index of the deployment to be built again."""
    await vector_index_repo.write_reset_every_index(
        detail=json.dumps({"reason": reason}), actor=actor, ch=ch
    )

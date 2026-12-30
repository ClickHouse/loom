"""Which memory keys a namespace holds now, for a caller that serves a key only while
the namespace holds a row at it."""

from __future__ import annotations

from collections.abc import Collection, Sequence

import server.memory.store as memory_repo
from server.core import label_scope
from server.memory.app.search import pg_validation


async def keys_held(org: str, namespace: str, memory_keys: Sequence[str]) -> set[str]:
    """The keys among `memory_keys` at which the namespace holds a row that is not
    deleted, under any agent, user or session, and that the request's label condition
    admits. Under the Postgres authority the read starts once ClickHouse holds every
    revision the namespace committed, or fails (`published_reads`). No key, no
    statement."""
    keys = sorted({k for k in memory_keys if k})
    if not keys:
        return set()
    label = await label_scope.scope(org, [namespace])
    async with pg_validation.published_reads(org, [namespace]):
        rows = await memory_repo.rows_at_keys(org, namespace, keys, label=label)
    return {str(r["memory_key"]) for r in rows if r["tombstoned_at"] is None}


async def keys_hidden(org: str, namespace: str, memory_keys: Collection[str]) -> set[str]:
    """The keys among `memory_keys` the request's label scope reads none of the rows of, in
    the namespace or its derived shadow, that it judges them by (`hidden_keys`): a key's
    live rows, else its newest deleted one. A key no row holds is not hidden. No key, no
    statement. For a read refused to a request bound below the namespace, since the
    read scope is not tested."""
    return (await memory_repo.hidden_keys(org, namespace, {k for k in memory_keys if k})).hidden

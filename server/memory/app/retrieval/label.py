"""The label scope a search reads its namespace under (`SearchQuery.label`)."""

from __future__ import annotations

from dataclasses import replace

from server.core import label_scope
from server.memory.domain.search_types import SearchQuery


async def labelled(q: SearchQuery) -> SearchQuery:
    """`q` with what its request may read of its namespace (`label_scope.scope`), loaded
    once a search: each leg renders its namespace condition from it. It holds no version
    an open publication request lets in (`label_scope.without_requested`): no search
    serves one, so a leg's read of the heads beside a hit (a set chunk's row, a chunk's
    parent) reads none either. A query moved to another namespace since its load loads
    that namespace's scope."""
    if q.label is not None and q.label.targets == (q.namespace,):
        return q
    scope = await label_scope.scope(q.org, [q.namespace])
    return replace(q, label=label_scope.without_requested(scope))

"""The label scope a search reads its namespace under (`SearchQuery.label`)."""

from __future__ import annotations

from dataclasses import replace

from server.core import label_scope
from server.memory.domain.search_types import SearchQuery


async def labelled(q: SearchQuery) -> SearchQuery:
    """`q` with what its request may read of its namespace (`label_scope.scope`), loaded
    once a search: each leg renders its namespace condition from it. A query moved to
    another namespace since its load loads that namespace's scope."""
    if q.label is not None and q.label.targets == (q.namespace,):
        return q
    return replace(q, label=await label_scope.scope(q.org, [q.namespace]))

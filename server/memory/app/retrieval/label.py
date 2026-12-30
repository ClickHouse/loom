"""The label scope a search reads its namespace under (`SearchQuery.label`)."""

from __future__ import annotations

from dataclasses import replace

from server.core import label_scope
from server.memory.domain.search_types import SearchQuery
from server.memory.store.reads import _hold_figures_under


async def labelled(q: SearchQuery) -> SearchQuery:
    """`q` with what its request may read of its namespace (`label_scope.scope`), loaded
    once a search: each leg renders its namespace condition from it. It holds no version
    an open publication request lets in (`label_scope.without_requested`): no search
    serves one, so a leg's read of the heads beside a hit (a set chunk's row, a chunk's
    parent) reads none either. A query moved to another namespace since its load loads
    that namespace's scope.

    Each leg reads its namespace by the names and judges a row after it reads it, and some
    read a table with no label column at all (an index, the term statistics), so a scope
    that can leave a row out holds the request's store figures back
    (`reads._hold_figures_under`), the scope a query carries too."""
    if q.label is not None and q.label.targets == (q.namespace,):
        await _hold_figures_under(q.org, q.label)
        return q
    scope = label_scope.without_requested(await label_scope.scope(q.org, [q.namespace]))
    await _hold_figures_under(q.org, scope)
    return replace(q, label=scope)

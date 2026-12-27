"""What a memory write sends to the coded copies of `ivf` scopes, `loom.memory_ivf` and
`loom.memory_chunk_ivf` (`vector_copy` in the memory domain): the namespaces whose rows
they hold, from each org's cached state, and the insert of a batch's copy rows. The
build's statements on the copies are `vector_copy`'s.
"""

from __future__ import annotations

import asyncio
from collections.abc import Iterable, Mapping
from typing import Any

from server.core.ch_writes import committed_insert_settings
from server.core.repo_base import _CHClient, _default_client
from server.core.vectors.index import state as index_state
from server.core.vectors.index.domain import IndexSpec, asks_clusters
from server.memory.domain.vector_index import MEMORY_INDEX


async def ivf_namespaces(
    rows: Iterable[Mapping[str, Any]], spec: IndexSpec
) -> frozenset[tuple[str, str]]:
    """The (org, namespace) pairs of a batch's `rows` whose copy of `spec`'s rows takes
    them, each looked up in its org's cached state, the orgs read concurrently: those
    whose `ivf` build is asked for (`domain.asks_clusters`), for the memory index one of
    whose scopes reads `ivf`, by its own `method` row or the namespace's, and for the
    chunk index one whose chunk method is `ivf` (`domain.follows_method`). Every spec of
    memory reads the memory index's state table. A scope whose `ivf` is the class
    default has no build and takes no copy row. An
    org whose state cannot be read takes none: the build's audit copies what a write
    left out. The copies take no room in the vector index cache, so they are written
    with every index turned off for the deployment too, which no read of them serves
    meanwhile, and a removal writes the purge request of such a namespace then too
    (`index_state.request_purge`)."""
    pairs = {(str(r["org"]), str(r["namespace"])) for r in rows}
    orgs = sorted({org for org, _namespace in pairs})
    found = await asyncio.gather(*(index_state.slot_values(MEMORY_INDEX, org) for org in orgs))
    values = dict(zip(orgs, found, strict=True))
    return frozenset(
        (org, namespace)
        for org, namespace in pairs
        if (of_org := values[org]) is not None and asks_clusters(spec, of_org, namespace)
    )


async def insert_copy_rows(
    table: str, rows: list[dict[str, Any]], *, ch: _CHClient | None = None
) -> None:
    """A batch's copy rows, committed before it returns: a write sends them before its
    base rows, and the build's rewrite before it deletes the rows it moved."""
    if rows:
        await (ch or _default_client()).insert(table, rows, settings=committed_insert_settings())

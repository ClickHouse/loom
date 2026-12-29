"""What a memory write sends to the coded copies of `ivf` scopes, `loom.memory_ivf` and
`loom.memory_chunk_ivf` (`vector_copy` in the memory domain): the namespaces whose rows
they hold and the band each one's rows take, from each org's cached state, and the
insert of a batch's copy rows. The build's statements on the copies are `vector_copy`'s.
"""

from __future__ import annotations

import asyncio
from collections.abc import Iterable, Mapping
from typing import Any, Final

from server.core import naming
from server.core.ch_writes import committed_insert_settings
from server.core.repo_base import _CHClient, _default_client
from server.core.vectors.index import methods
from server.core.vectors.index import state as index_state
from server.core.vectors.index.classes import CHUNKS_SCOPE
from server.core.vectors.index.domain import IVF, METHOD, IndexSpec, asks_clusters
from server.memory.domain.vector_copy import band_of
from server.memory.domain.vector_index import MEMORY_INDEX

# The row of a namespace that names the band of its rows in each copy (`band_of`):
# `band` for `loom.memory_ivf`, `band/memory/chunks` for `loom.memory_chunk_ivf`. Its
# build writes it when it first trains the copy.
BAND_SLOT: Final = methods.slot("band", "memory")
CHUNK_BAND_SLOT: Final = methods.slot("band", "memory", CHUNKS_SCOPE)


async def ivf_bands(
    rows: Iterable[Mapping[str, Any]], spec: IndexSpec, *, band_slot: str
) -> dict[tuple[str, str], int]:
    """The (org, namespace) pairs of a batch's `rows` whose copy of `spec`'s rows takes
    them, each with the band its `band_slot` row names for that copy's rows, looked up
    in its org's cached state, the orgs read concurrently: those whose `ivf` build is
    asked for (`domain.asks_clusters`), for the memory index one of whose scopes reads
    `ivf`, by its own `method` row or the namespace's, and for the chunk index one whose
    chunk method is `ivf` (`domain.follows_method`); and for an index whose plane builds
    a derived shadow's clusters (`IndexSpec.shadow_slots`) the shadow of each target
    whose derived `method` row says `ivf`, whose memories `loom.memory_ivf` holds for
    those clusters (`server/memory/app/shadow_clusters.py`). A shadow holds no row of
    its own, so its rows take the shared buckets, band 0. Every spec of memory reads the
    memory index's state table. A scope whose `ivf` is the class default has no build and
    takes no copy row. An org whose state cannot be read takes none: the build's audit
    copies what a write left out. The copies take no room in the vector index cache, so
    they are written with every index turned off for the deployment too, which no read of
    them serves meanwhile, and a removal writes the purge request of such a namespace
    then too (`index_state.request_purge`)."""
    pairs = {(str(r["org"]), str(r["namespace"])) for r in rows}
    orgs = sorted({org for org, _namespace in pairs})
    found = await asyncio.gather(*(index_state.slot_values(MEMORY_INDEX, org) for org in orgs))
    values = dict(zip(orgs, found, strict=True))
    return {
        (org, namespace): band_of(of_org.get((namespace, band_slot), ""))
        for org, namespace in pairs
        if (of_org := values[org]) is not None and _copied(spec, of_org, namespace)
    }


def _copied(spec: IndexSpec, values: Mapping[tuple[str, str], str], namespace: str) -> bool:
    """Whether the copy of `spec`'s rows takes the namespace's (`ivf_bands`), from the
    values of its org's rows by (namespace, slot)."""
    if spec.shadow_slots and naming.is_shadow(namespace):
        held = values.get((naming.target_of(namespace), f"{METHOD}/{spec.shadow_slots}"))
        return held == IVF
    return asks_clusters(spec, values, namespace)


async def insert_copy_rows(
    table: str, rows: list[dict[str, Any]], *, ch: _CHClient | None = None
) -> None:
    """A batch's copy rows, committed before it returns: a write sends them before its
    base rows, and the build's rewrite before it deletes the rows it moved."""
    if rows:
        await (ch or _default_client()).insert(table, rows, settings=committed_insert_settings())

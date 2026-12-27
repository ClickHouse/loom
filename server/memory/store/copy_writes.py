"""What a memory write sends to the coded copies of `ivf` scopes, `loom.memory_ivf` and
`loom.memory_chunk_ivf` (`vector_copy` in the memory domain): the namespaces whose rows
they hold, from each org's cached state, and the insert of a batch's copy rows. The
build's statements on the copies are `vector_copy`'s.
"""

from __future__ import annotations

import asyncio
from collections.abc import Sequence
from typing import Any

from server.core.ch_writes import committed_insert_settings
from server.core.repo_base import _CHClient, _default_client
from server.core.vectors.index import state as index_state
from server.core.vectors.index.domain import IVF, METHOD
from server.memory.domain.vector_index import MEMORY_INDEX


async def ivf_namespaces(orgs: Sequence[str]) -> frozenset[tuple[str, str]]:
    """The (org, namespace) pairs of `orgs` whose memory `method` row says `ivf`, from
    each org's cached state, the orgs read concurrently: the namespaces whose memory and
    chunk rows the copies hold, which the `ivf` build begins for. A scope whose `ivf` is
    the class default has no build and takes no copy row. An org whose state cannot be
    read takes none: the build's audit copies what a write left out. The copies take no
    room in the vector index cache, so they are written with every index turned off for
    the deployment too, which no read of them serves meanwhile."""
    if not orgs:
        return frozenset()
    found = await asyncio.gather(*(index_state.slot_values(MEMORY_INDEX, org) for org in orgs))
    return frozenset(
        (org, namespace)
        for org, values in zip(orgs, found, strict=True)
        if values
        for (namespace, slot), value in values.items()
        if slot == METHOD and value == IVF
    )


async def insert_copy_rows(
    table: str, rows: list[dict[str, Any]], *, ch: _CHClient | None = None
) -> None:
    """A batch's copy rows, committed before it returns: a write sends them before its
    base rows, and the build's rewrite before it deletes the rows it moved."""
    if rows:
        await (ch or _default_client()).insert(table, rows, settings=committed_insert_settings())

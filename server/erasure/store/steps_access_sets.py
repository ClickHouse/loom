"""Erasure statements of the access sets of access mirrors (`loom.vector_access_sets`,
`server/core/vectors/index/access_sets.py`): one row a distinct access list among a
mirror's documents, the hashes of its access keys and its copy rows.

A namespace's sets go with it. A set row holds each access key as its hash and no
address, so a user erasure has nothing to take from it. A mirror's copy rows follow
`loom.chunk_ivf`'s own steps.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Final

from server.core.repo_base import _CHClient
from server.erasure.store.mutations import delete_scoped
from server.erasure.store.predicates import NS_EQ

ACCESS_SETS: Final = "loom.vector_access_sets"


async def delete_access_sets_by_namespace(
    org: str, namespace: str | Sequence[str], *, ch: _CHClient | None = None
) -> int:
    """Every access set of the mirrors in scope. The rows deleted."""
    return await delete_scoped(
        ACCESS_SETS, org=org, scope_where=NS_EQ, params={"ns": namespace}, ch=ch
    )

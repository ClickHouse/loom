"""The build of each namespace's memory vector index: core's build
(`server/core/vectors/index/build.py`) over the statements of
`server/memory/store/vector_index.py`, with the erasure steps, the embedder, the audit
log, the worker's pass context and the namespace's retention as its hooks.

Each scope of a namespace is a build unit (`MEMORY_INDEX.scopes`): it gets an index when
its own `method` row, or else the namespace's, says `hnsw`, and its build fills, checks,
swaps and drops that scope's partitions alone under the scope's `build` row
(`repo.ScopeStore`). Nothing here writes a `method` row. A unit's build waits for a
build slot and for room in the vector index memory budget
(`server/core/vectors/index/budget.py`), as every index's does, and every index is
turned off while that budget is 0: the build then drops every partition. The slots it
counts include the document builds, and each scope's build takes one. The index holds
a value row and a key row per version, and the recall check scores the two legs apart.

The namespace's memory chunks take an index of their own, `loom.memory_chunk_vectors`
(`MEMORY_CHUNKS`), built by the same worker pass in the same budget. It follows the
namespace's two memory scopes (`IndexSpec.follows`): it gets an index while either
scope's method is `hnsw`, a scope's reset builds it again, and it keeps its own `build`
and purge rows (`IndexSpec.own_slots`).

A namespace one of whose memory scopes reads `ivf` takes the `ivf` build of its coded
copy `loom.memory_ivf`, which holds both scopes' rows, and while neither reads `hnsw`
that of `loom.memory_chunk_ivf` in place of the chunk graph (`vector_ivf_build`): each
plane's pass runs it after its `hnsw` turns, in the same budget. The memory plane's then
builds the clusters of each derived shadow whose target's `method/memory/derived` row
says `ivf` (`shadow_clusters`).
"""

from __future__ import annotations

import itertools
import time
from collections.abc import Collection
from typing import Final

from server.core.vectors.index import build
from server.core.vectors.index import state as index_state
from server.embedding import get_embedder
from server.erasure.app import saga_steps
from server.identity.app import retention_stamp
from server.memory.app import shadow_clusters, vector_ivf_build
from server.memory.domain import chunk_vector_index as chunk_index
from server.memory.domain import vector_index as memory_index
from server.memory.domain.vector_index import INDEX_SPECS, MEMORY_CHUNK_INDEX, MEMORY_INDEX
from server.memory.store import chunk_vector_index as chunk_repo
from server.memory.store import vector_index as repo
from server.observability import audit
from server.settings import settings
from server.workers import pass_context

WORKER = MEMORY_INDEX.worker


def _model() -> str:
    return get_embedder().model_name


async def _after_memory_pass(after: build.AfterPass) -> dict[str, int]:
    """The memory plane's other builds over its pass's state read: the `ivf` turns of
    the namespaces, then those of the derived shadows, in the same budget."""
    outcome = await vector_ivf_build.run_facts(after)
    return {**outcome, **await shadow_clusters.run_once(after)}


HOOKS = build.BuildHooks(
    drop=saga_steps.drop_memory_vectors_of_build,
    delete_build_row=saga_steps.delete_memory_vector_build_row,
    drop_partitions=saga_steps.drop_vector_partitions_of_build,
    audit=audit.emit,
    model=_model,
    check_stop=pass_context.check_stop,
    note_failure=pass_context.note_failure,
    resume_cursor=pass_context.resume_cursor,
    set_cursor=pass_context.set_cursor,
    expiry_days=retention_stamp.index_ttl_days,
)
MEMORY = build.Plane(
    MEMORY_INDEX,
    store_of=repo.ScopeStore,
    hooks=HOOKS,
    batch_rows=memory_index.FILL_BATCH_ROWS,
    spare_keys=memory_index.CANDIDATE_SPARE_KEYS,
    parse_key=memory_index.parse_key,
    worn=memory_index.worn,
    indexes=INDEX_SPECS,
    indexed=repo.indexed,
    after_pass=_after_memory_pass,
    leg_of=memory_index.leg_of,
)


async def _never_expires(
    _table: str, scopes: Collection[tuple[str, str]]
) -> dict[tuple[str, str], int]:
    """No chunk row expires: `loom.memory_chunks` keeps no retention window."""
    return dict.fromkeys(scopes, 0)


HOOKS_CHUNKS = build.BuildHooks(
    drop=saga_steps.drop_memory_chunk_vectors_of_build,
    delete_build_row=saga_steps.delete_memory_chunk_vector_build_row,
    drop_partitions=saga_steps.drop_vector_partitions_of_build,
    audit=audit.emit,
    model=_model,
    check_stop=pass_context.check_stop,
    note_failure=pass_context.note_failure,
    resume_cursor=pass_context.resume_cursor,
    set_cursor=pass_context.set_cursor,
    expiry_days=_never_expires,
)
MEMORY_CHUNKS = build.Plane(
    MEMORY_CHUNK_INDEX,
    store_of=lambda _scope: chunk_repo,
    hooks=HOOKS_CHUNKS,
    batch_rows=memory_index.FILL_BATCH_ROWS,
    spare_keys=memory_index.CANDIDATE_SPARE_KEYS,
    parse_key=chunk_index.parse_key,
    worn=chunk_index.worn,
    indexes=INDEX_SPECS,
    indexed=chunk_repo.indexed,
    after_pass=vector_ivf_build.run_chunks,
)


# The order of the two indexes' turns in a pass, the other one each pass: the index that
# goes second has what is left of the pass's budget, so neither waits behind the other's
# builds for more than one pass.
_ORDERS: Final = itertools.cycle(((MEMORY, MEMORY_CHUNKS), (MEMORY_CHUNKS, MEMORY)))


async def run_once() -> dict[str, int]:
    """One pass of the build over every namespace that holds a state row: the memory
    index's turns and the chunk index's in one pass's budget, in the order `_ORDERS`
    gives, the chunk index's outcomes named `chunks.<outcome>`."""
    started = time.monotonic()
    out: dict[str, int] = {}
    for plane in next(_ORDERS):
        prefix = "chunks." if plane is MEMORY_CHUNKS else ""
        outcome = await build.run_once(plane, started=started)
        out.update({f"{prefix}{name}": n for name, n in outcome.items()})
    return out


async def graph_rows(org: str, namespace: str, scope: str, *, chunks: bool) -> int:
    """The rows the scope's graph holds once built, and with `chunks` the namespace's
    chunk graph too, at the model and the width a build takes (the embedder's model, the
    width the index table declares): what `knowledge.vector_search_set` prices a memory
    scope's graph by, the chunk graph's when the set builds it again too
    (`methods.Switch.followers`)."""
    dim = await index_state.declared_width(MEMORY_INDEX) or settings.embedding_dim
    memories = await repo.graph_rows(org, namespace, scope=scope, model=_model(), dim=dim)
    return memories + await chunk_graph_rows(org, namespace) if chunks else memories


async def copy_rows(org: str, namespace: str) -> int:
    """The rows the namespace's coded copy `loom.memory_ivf` holds once filled, a row of
    each leg of each head of both scopes, as each scope's graph would
    (`methods.build_scope`): what `knowledge.vector_search_set` prices a memory scope's
    clusters by."""
    return sum(
        [await graph_rows(org, namespace, scope, chunks=False) for scope in MEMORY_INDEX.scopes]
    )


async def chunk_graph_rows(org: str, namespace: str) -> int:
    """The rows the namespace's chunk graph holds once built, at the model and the width
    a build takes: what the build's discovery prices a chunk graph still to load by."""
    dim = await index_state.declared_width(MEMORY_INDEX) or settings.embedding_dim
    return await chunk_repo.graph_rows(org, namespace, model=_model(), dim=dim)

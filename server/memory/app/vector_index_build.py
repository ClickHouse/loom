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
"""

from __future__ import annotations

from server.core.vectors.index import build
from server.core.vectors.index import state as index_state
from server.embedding import get_embedder
from server.erasure.app import saga_steps
from server.identity.app import retention_stamp
from server.memory.domain import vector_index as memory_index
from server.memory.domain.vector_index import INDEX_SPECS, MEMORY_INDEX
from server.memory.store import vector_index as repo
from server.observability import audit
from server.settings import settings
from server.workers import pass_context

WORKER = MEMORY_INDEX.worker


def _model() -> str:
    return get_embedder().model_name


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
    store=None,
    hooks=HOOKS,
    batch_rows=memory_index.FILL_BATCH_ROWS,
    spare_keys=memory_index.CANDIDATE_SPARE_KEYS,
    parse_key=memory_index.parse_key,
    worn=memory_index.worn,
    indexes=INDEX_SPECS,
    orphans=repo.orphans,
    leg_of=memory_index.leg_of,
    scoped=repo.ScopeStore,
)


async def run_once() -> dict[str, int]:
    """One pass of the build over every namespace that holds a state row."""
    return await build.run_once(MEMORY)


async def graph_rows(org: str, namespace: str, scope: str) -> int:
    """The rows the scope's graph holds once built, at the model and the width a build
    takes (the embedder's model, the width the index table declares): what
    `knowledge.vector_search_set` prices a memory scope's graph by."""
    dim = await index_state.declared_width(MEMORY_INDEX) or settings.embedding_dim
    return await repo.graph_rows(org, namespace, scope=scope, model=_model(), dim=dim)

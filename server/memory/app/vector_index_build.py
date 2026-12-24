"""The build of each namespace's memory vector index: core's build
(`server/core/vectors/index/build.py`) over the statements of
`server/memory/store/vector_index.py`, with the erasure steps, the embedder, the audit
log, the worker's pass context and the namespace's retention as its hooks.

A namespace gets an index when its `method` row says `hnsw`; nothing here writes that
row. Its build waits for a build slot and for room in the vector index memory budget
(`server/core/vectors/index/budget.py`), as every index's does, and every index is
turned off while that budget is 0: the build then drops every partition.
"""

from __future__ import annotations

from collections.abc import Collection

from server.core.vectors.index import build
from server.embedding import get_embedder
from server.erasure.app import saga_steps
from server.identity.app import retention_stamp
from server.memory.domain import vector_index as memory_index
from server.memory.domain.vector_index import INDEX_SPECS, MEMORY_INDEX
from server.memory.store import vector_index as repo
from server.observability import audit
from server.settings import settings
from server.storage import retention_overrides
from server.workers import pass_context

WORKER = MEMORY_INDEX.worker


def _model() -> str:
    return get_embedder().model_name


async def ttl_days(scopes: Collection[tuple[str, str]]) -> dict[tuple[str, str], int]:
    """The days after its search document's `created_at` a row of each namespace's memory
    index expires, as the index table's TTL decides it; 0: never. The namespaces' own and
    org windows come from the writers' cached retention stamps, in one read."""
    found = await retention_stamp.stamps(set(scopes))
    table = MEMORY_INDEX.index_table
    return {
        scope: retention_overrides.ttl_days(
            table, settings, s.retention_days or s.org_retention_days
        )
        for scope, s in found.items()
    }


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
    ttl_days=ttl_days,
)
MEMORY = build.Plane(
    MEMORY_INDEX,
    repo,
    HOOKS,
    batch_rows=memory_index.FILL_BATCH_ROWS,
    spare_keys=memory_index.CANDIDATE_SPARE_KEYS,
    parse_key=memory_index.parse_key,
    worn=memory_index.worn,
    indexes=INDEX_SPECS,
)


async def run_once() -> dict[str, int]:
    """One pass of the build over every namespace that holds a state row."""
    return await build.run_once(MEMORY)

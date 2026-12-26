"""The build of each namespace's memory vector index: core's build
(`server/core/vectors/index/build.py`) over the statements of
`server/memory/store/vector_index.py`, with the erasure steps, the embedder, the audit
log and the worker's pass context as its hooks.

A namespace gets an index when its `method` row says `hnsw`; nothing here writes that
row, but for the rows a build of the index that chose its own namespaces wrote in the
worker's name, which `clear_selection` turns back to the scan. Its build
waits for a build slot and for room in the vector index memory budget
(`server/core/vectors/index/budget.py`), as every index's does, and every index is
turned off while that budget is 0: the build then drops every partition. The slots it
counts include the document builds and each document copy under way
(`vector_copy_backfill.held_flights`). The index holds a value row and a key row per
version, and the recall check scores the two legs apart.
"""

from __future__ import annotations

from server.core.vectors.index import build
from server.core.vectors.index import domain as vi
from server.core.vectors.index import state as index_state
from server.embedding import get_embedder
from server.erasure.app import saga_steps
from server.knowledge.app import vector_copy_backfill
from server.memory.domain import vector_index as memory_index
from server.memory.domain.vector_index import INDEX_SPECS, MEMORY_INDEX
from server.memory.store import vector_index as repo
from server.observability import audit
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
    held_flights=vector_copy_backfill.held_flights,
    leg_of=memory_index.leg_of,
)

# Whether this process found no selection row left: none is written since, so its later
# passes send no read for them. Another process finds the same at its first pass.
_selection_cleared = False


async def clear_selection() -> int:
    """Write `brute_force`, the scan, over every memory `method` row that says `hnsw` in
    the index worker's own name: the rows a build of the index that chose its own
    namespaces, the largest ones, wrote. Memory searches read the graph of a namespace
    whose method is `hnsw`, so a namespace nobody chose would otherwise move to it; the
    build turns its index off and drops its partitions instead, once every search has
    read the row. An admin's `hnsw` row carries the admin's actor and stays. How many
    rows it wrote."""
    global _selection_cleared
    if _selection_cleared:
        return 0
    actor = MEMORY_INDEX.actor
    chosen = await repo.selected(actor=actor)
    for org, namespace in chosen:
        await index_state.write_method(MEMORY_INDEX, org, namespace, vi.BRUTE_FORCE, actor=actor)
    for org in {org for org, _ in chosen}:
        index_state.forget(MEMORY_INDEX, org)
    _selection_cleared = not chosen
    return len(chosen)


async def run_once() -> dict[str, int]:
    """One pass: the selection rows back to the scan (`clear_selection`), then the
    build over every namespace that holds a state row."""
    cleared = 0
    try:
        cleared = await clear_selection()
    except Exception as e:  # noqa: BLE001 — the build of every namespace must still run
        pass_context.note_failure(e, "memory vector index selection rows")
    outcome = await build.run_once(MEMORY)
    return {**outcome, "selection_cleared": cleared} if cleared else outcome

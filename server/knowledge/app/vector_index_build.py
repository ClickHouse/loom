"""The build of each namespace's document vector index: core's build
(`server/core/vectors/index/build.py`) over the chunk statements of
`server/knowledge/store/vector_index.py`, with the erasure steps, the embedder, the
audit log, the worker's pass context and the namespace's retention as its hooks."""

from __future__ import annotations

from collections.abc import Collection

from server.core.vectors.index import build
from server.embedding import get_embedder
from server.erasure.app import saga_steps
from server.identity.app import retention_stamp
from server.knowledge.domain import vector_index as docs
from server.knowledge.store import vector_index as repo
from server.memory.domain.vector_index import INDEX_SPECS
from server.observability import audit
from server.settings import settings
from server.storage import retention_overrides
from server.workers import pass_context

WORKER = docs.DOCUMENT_INDEX.worker


def _model() -> str:
    return get_embedder().model_name


async def ttl_days(scopes: Collection[tuple[str, str]]) -> dict[tuple[str, str], int]:
    """The days after its chunk's `created_at` a row of each namespace's document index
    expires, as the index table's TTL decides it; 0: never. The namespaces' own and org
    windows come from the writers' cached retention stamps, in one read."""
    found = await retention_stamp.stamps(set(scopes))
    table = docs.DOCUMENT_INDEX.index_table
    return {
        scope: retention_overrides.ttl_days(
            table, settings, s.retention_days or s.org_retention_days
        )
        for scope, s in found.items()
    }


HOOKS = build.BuildHooks(
    drop=saga_steps.drop_chunk_vectors_of_build,
    delete_build_row=saga_steps.delete_chunk_vector_build_row,
    drop_partitions=saga_steps.drop_vector_partitions_of_build,
    audit=audit.emit,
    model=_model,
    check_stop=pass_context.check_stop,
    note_failure=pass_context.note_failure,
    resume_cursor=pass_context.resume_cursor,
    set_cursor=pass_context.set_cursor,
    ttl_days=ttl_days,
)
DOCUMENTS = build.Plane(
    docs.DOCUMENT_INDEX,
    repo,
    HOOKS,
    batch_rows=docs.FILL_BATCH_ROWS,
    spare_keys=docs.CANDIDATE_SPARE_KEYS,
    parse_key=docs.parse_key,
    worn=docs.worn,
    indexes=INDEX_SPECS,
)


async def run_once() -> dict[str, int]:
    """One pass of the document index build over every namespace that holds a state
    row (`build.run_once`)."""
    return await build.run_once(DOCUMENTS)

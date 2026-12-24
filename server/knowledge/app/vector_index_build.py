"""The build of each namespace's document vector index: core's build
(`server/core/vectors/index/build.py`) over the chunk statements of
`server/knowledge/store/vector_index.py`, with the erasure steps, the embedder, the
audit log and the worker's pass context as its hooks."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from server.core.vectors.index import build
from server.embedding import get_embedder
from server.erasure.app import saga_steps
from server.knowledge.domain import vector_index as docs
from server.knowledge.store import vector_index as repo
from server.memory.domain.vector_index import INDEX_SPECS
from server.observability import audit
from server.workers import pass_context

WORKER = docs.DOCUMENT_INDEX.worker


def _model() -> str:
    return get_embedder().model_name


async def _audit(event: str, org: str, namespace: str, subject: Mapping[str, Any]) -> None:
    """One audit row of the build's, written by its worker's actor; never raises."""
    await audit.emit(
        event, org=org, namespace=namespace, actor=docs.DOCUMENT_INDEX.actor, subject=dict(subject)
    )


HOOKS = build.BuildHooks(
    drop=saga_steps.drop_chunk_vectors_of_build,
    delete_build_row=saga_steps.delete_chunk_vector_build_row,
    drop_partitions=saga_steps.drop_vector_partitions_of_build,
    audit=_audit,
    model=_model,
    check_stop=pass_context.check_stop,
    note_failure=pass_context.note_failure,
    resume_cursor=pass_context.resume_cursor,
    set_cursor=pass_context.set_cursor,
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

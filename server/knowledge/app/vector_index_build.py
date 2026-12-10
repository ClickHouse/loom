"""The build of each namespace's document vector index: core's build
(`server/core/vectors/index/build.py`) over the chunk statements of
`server/knowledge/store/vector_index.py`, with the erasure steps, the embedder and the
worker's pass context as its hooks."""

from __future__ import annotations

from server.core.vectors.index import build
from server.embedding import get_embedder
from server.erasure.app import saga_steps
from server.knowledge.domain.vector_index import DOCUMENT_INDEX
from server.knowledge.store import vector_index as repo
from server.workers import pass_context

WORKER = DOCUMENT_INDEX.worker
MAX_PASS_SECONDS = build.MAX_PASS_SECONDS


async def _drop(org: str, namespace: str) -> None:
    await saga_steps.drop_chunk_vectors_of_build(org, namespace)


async def _delete_build_row(org: str, namespace: str) -> None:
    await saga_steps.delete_chunk_vector_build_row(org, namespace)


def _model() -> str:
    return get_embedder().model_name


def _check_stop() -> None:
    pass_context.check_stop()


def _note_failure(exc: BaseException, what: str) -> None:
    pass_context.note_failure(exc, what)


def _resume_cursor() -> str:
    return pass_context.resume_cursor()


def _set_cursor(value: str) -> None:
    pass_context.set_cursor(value)


# Each hook looks its step up when it runs, so a test that replaces the step reaches it.
HOOKS = build.BuildHooks(
    drop=_drop,
    delete_build_row=_delete_build_row,
    model=_model,
    check_stop=_check_stop,
    note_failure=_note_failure,
    resume_cursor=_resume_cursor,
    set_cursor=_set_cursor,
    index_specs=(DOCUMENT_INDEX,),
)
DOCUMENTS = build.Plane(DOCUMENT_INDEX, repo, HOOKS)


async def run_once() -> dict[str, int]:
    """One pass of the document index build over every namespace that holds a state
    row (`build.run_once`)."""
    return await build.run_once(DOCUMENTS)

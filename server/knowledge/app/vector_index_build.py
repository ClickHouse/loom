"""The build of each namespace's document vector index: core's build
(`server/core/vectors/index/build.py`) over the chunk statements of
`server/knowledge/store/vector_index.py`, with the erasure steps, the embedder and the
worker's pass context as its hooks, then the `ivf` build of each namespace whose method
is `ivf` (`vector_ivf_build`), then the back-fill of every namespace's coded copy
(`vector_copy_backfill`), then the upkeep of every clustered copy
(`vector_ivf_maintenance`)."""

from __future__ import annotations

from server.core import governance_journal
from server.core.vectors.index import build
from server.embedding import get_embedder
from server.erasure.app import saga_steps
from server.knowledge.app import (
    vector_copy_backfill,
    vector_copy_fill,
    vector_ivf_build,
    vector_ivf_maintenance,
)
from server.knowledge.domain import vector_index as docs
from server.knowledge.store import vector_index as repo
from server.memory.domain.vector_index import INDEX_SPECS
from server.workers import pass_context

WORKER = docs.DOCUMENT_INDEX.worker


def _model() -> str:
    return get_embedder().model_name


async def _after_pass(after: build.AfterPass) -> dict[str, int]:
    """The `ivf` builds, then the copy back-fill, then the upkeep of the clustered copies,
    over the `hnsw` pass's state read, inside its budget, of which the first two leave
    the upkeep its end; they take their slots from the builds in flight it left: a slot
    the `ivf` turns take is one the back-fill finds taken. The deletes the build and the
    back-fill name a journal path for are theirs (`vector_index.ivf_build`); the others,
    copy rows moved into another cluster and centroid generations no read routes by, are
    the upkeep's housekeeping (`knowledge.vector_upkeep`)."""
    with governance_journal.not_journalled("knowledge.vector_upkeep"):
        outcome = await vector_ivf_build.run_once(after)
        outcome |= await vector_copy_backfill.run_once(after)
        return outcome | await vector_ivf_maintenance.run_once(after)


class _Statements:
    """The chunk statements the build sends (`vector_index`), but for the recall check's
    exact neighbours, read from the namespace's coded copy once a read takes that copy
    (`vector_copy_fill.copies_serve`)."""

    batch_end = staticmethod(repo.batch_end)
    missing = staticmethod(repo.missing)
    fill = staticmethod(repo.fill)
    counts = staticmethod(repo.counts)
    parts = staticmethod(repo.parts)
    sample = staticmethod(repo.sample)
    held_keys = staticmethod(repo.held_keys)
    nearest_keys = staticmethod(repo.nearest_keys)
    candidates_of_stored = staticmethod(repo.candidates_of_stored)
    orphans = staticmethod(repo.orphans)
    load_probe = staticmethod(repo.load_probe)

    @staticmethod
    async def exact_neighbours(
        org: str,
        namespace: str,
        *,
        model: str,
        dim: int,
        of: tuple[str, int, int],
        count: int,
    ) -> dict[tuple[str, int, int], float]:
        from_copy = await vector_copy_fill.copies_serve(org, [namespace], model=model)
        return await repo.exact_neighbours(
            org, namespace, model=model, dim=dim, of=of, count=count, from_copy=from_copy
        )


HOOKS = build.BuildHooks(
    drop=saga_steps.drop_chunk_vectors_of_build,
    delete_build_row=saga_steps.delete_chunk_vector_build_row,
    model=_model,
    check_stop=pass_context.check_stop,
    note_failure=pass_context.note_failure,
    resume_cursor=pass_context.resume_cursor,
    set_cursor=pass_context.set_cursor,
)
DOCUMENTS = build.Plane(
    docs.DOCUMENT_INDEX,
    _Statements(),
    HOOKS,
    batch_rows=docs.FILL_BATCH_ROWS,
    spare_keys=docs.CANDIDATE_SPARE_KEYS,
    parse_key=docs.parse_key,
    worn=docs.worn,
    indexes=INDEX_SPECS,
    after_pass=_after_pass,
    held_flights=vector_copy_backfill.held_flights,
)


async def run_once() -> dict[str, int]:
    """One pass of the document index build over every namespace that holds a state
    row (`build.run_once`), with the `ivf` builds and the copy back-fill over the same
    read."""
    return await build.run_once(DOCUMENTS)

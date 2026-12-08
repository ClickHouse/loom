"""Every statement that makes a chunk live writes its index row first.

A namespace whose document vector search method is `hnsw` has a row in
`loom.chunk_vectors` for each live chunk of the serving model. A live chunk with no
index row is a chunk no index search finds, so the order is fixed here, for the three
ways a chunk becomes live: a batch insert, a move's copy and a restore. The index row
goes in first and its failure is the write's failure, before `loom.chunks` holds
anything. A chunk statement that fails after it leaves an index row with no live
chunk, which no read returns.

A namespace with no method row costs one cached lookup and the chunk statement alone.
Retiring and deleting chunks write nothing to the index table.
"""

from __future__ import annotations

import logging
from collections.abc import AsyncIterator, Sequence
from contextlib import asynccontextmanager
from datetime import datetime
from typing import TYPE_CHECKING, Any, cast

from server.core.error_summary import error_summary
from server.core.errors import BackendUnavailableError
from server.core.logging_config import log_value
from server.embedding import get_embedder
from server.knowledge.app import vector_index_state
from server.knowledge.domain import vector_index
from server.knowledge.store import chunks as chunks_repo
from server.knowledge.store import restore as restore_repo
from server.knowledge.store import vector_index as vector_index_repo
from server.memory.app.provenance import writer_actor

if TYPE_CHECKING:
    from server.knowledge.store.chunks import ChunkInsertRow

log = logging.getLogger(__name__)


@asynccontextmanager
async def _index_write(namespace: str) -> AsyncIterator[None]:
    """A failed index statement answers a retryable 503 that names the remedy."""
    try:
        yield
    except Exception as e:
        log.warning(
            "knowledge write: the vector index of %s was not written: %s",
            log_value(namespace),
            error_summary(e),
        )
        raise BackendUnavailableError(
            vector_index.INDEX_NOT_WRITTEN, operation="knowledge.vector_index"
        ) from e


async def insert_chunks(rows: list[ChunkInsertRow]) -> int:
    """Insert a chunk batch: first the index rows of its namespaces whose method is
    `hnsw` (the rows of the serving document model, at its width), then the chunks."""
    if not rows:
        return 0
    index_rows: list[dict[str, Any]] = []
    # The org and namespace of the batch's own rows, never a caller's value.
    for org in sorted({r["org"] for r in rows}):
        namespaces = await vector_index_state.indexed_namespaces(org)
        if not namespaces:
            continue
        embedder = get_embedder()
        index_rows += vector_index.index_rows(
            (cast("dict[str, Any]", r) for r in rows if r["org"] == org),
            namespaces=namespaces,
            model=embedder.model_name,
            width=embedder.dim,
        )
    if index_rows:
        async with _index_write(index_rows[0]["namespace"]):
            await vector_index_repo.insert_index_rows(index_rows)
    return await chunks_repo.insert_chunks(rows)


async def copy_revision(
    org: str,
    namespace: str,
    source_uri: str,
    *,
    revision: int,
    upto_version: int,
    to_namespace: str,
    to_version: int,
    to_revision: int,
) -> bool:
    """A move's copy of a document's chunks into `to_namespace`
    (`chunks.copy_revision`), its index rows first when that namespace's method is
    `hnsw`. Whether every chunk landed."""
    if to_namespace in await vector_index_state.indexed_namespaces(org):
        embedder = get_embedder()
        async with _index_write(to_namespace):
            await vector_index_repo.copy_revision_rows(
                org,
                namespace,
                source_uri,
                revision=revision,
                upto_version=upto_version,
                to_namespace=to_namespace,
                to_version=to_version,
                model=embedder.model_name,
                dim=embedder.dim,
            )
    return await chunks_repo.copy_revision(
        org,
        namespace,
        source_uri,
        revision=revision,
        upto_version=upto_version,
        to_namespace=to_namespace,
        to_version=to_version,
        to_revision=to_revision,
    )


async def unretire(
    org: str, namespace: str, source_uri: str, versions: Sequence[int], at: datetime
) -> None:
    """A restore's un-retirement of a document's ingestions (`restore.unretire`), their
    index rows filled first when the namespace's method is `hnsw`."""
    if namespace in await vector_index_state.indexed_namespaces(org):
        embedder = get_embedder()
        async with _index_write(namespace):
            await vector_index_repo.fill_versions(
                org, namespace, source_uri, versions, model=embedder.model_name, dim=embedder.dim
            )
    await restore_repo.unretire(org, namespace, source_uri, versions, at)


async def reset_after_erasure(org: str, namespace: str) -> None:
    """Ask for the namespace's index to be built again: a write that raced an erasure
    put a vector in it that the erasure's own step may have run too early to remove.
    A namespace with no index gets no row; one whose state cannot be read gets it.
    Never raises: the write it follows has its own answer, and the erasure's step
    resets the index too."""
    rows = await vector_index_state.state_rows(org)
    if rows is not None and namespace not in vector_index.indexed_namespaces(rows):
        return
    try:
        await vector_index_state.request_reset(
            org,
            [namespace],
            vector_index.RESET_ERASURE,
            actor=writer_actor("process:knowledge-write"),
        )
    except Exception as e:  # noqa: BLE001 — the write's own answer stands, not this
        log.error(
            "knowledge write: no index reset was requested for %s: %s",
            log_value(namespace),
            error_summary(e),
        )

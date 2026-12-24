"""Every statement that makes a chunk live writes its vector copy row and its index row
first.

Each chunk row that carries a vector has a row in `loom.chunk_ivf`, the narrow coded
copy of its vector (`server/knowledge/domain/vector_copy.py`), whatever its namespace's
search method, except in a derived shadow, which a search only scans
(`vector_copy.holds`). A namespace whose document vector search method is `hnsw` also has a row
in `loom.chunk_vectors` for each live chunk of the serving model. A live chunk with no
copy or index row is a chunk a read of those tables misses, so the order is fixed here,
for the three ways a chunk becomes live: a batch insert, a copy (a move's, a re-flag's
or a tag rewrite's) and a restore. The copy row goes in first, then the index row, and
the failure of either is the write's failure, before `loom.chunks` holds anything. A
chunk statement that fails after them leaves rows with no live chunk, which no read
returns.

A row of a namespace with a serving centroid generation takes its cluster, assigned by
the process's cached centroids; any other row the fresh tier (`cid` 0), which every read
probes, so a row is found by the first read after its write either way.

A write takes copy rows once every live replica runs the copy's migration: an older
replica's erasure has no step for the table. Until then it takes none, and the copy of
a namespace written meanwhile is not complete. Once this process has seen every replica
at that migration, or once the namespace's copy has been started (its `copy/documents`
slot), a write that cannot confirm it refuses with a retryable 503 rather than leave a
chunk out of the copy; a slot that cannot be read refuses the same way. A workers child
writes no instance row and reads no replica list, so a process with no recent read of the
list reads it itself, at most once a heartbeat interval as a heartbeat does, and that
read answers its writes until the next one. It is kept here, not in the process's list
(`instances.live_rows`): it opens no other gate of the process. The writes that find no
list share one read of it, and a read that failed or found no live replica keeps the
gate closed until the next one. A restore writes no copy row: the copy keeps the rows of
retired versions.

An index row has the width the table's index is declared for. Where the serving model
has another width, as on a plain deployment whose model was chosen at another width
than the configured one until its next embedding rebuild, a write takes no index row:
a part that holds a vector of another width cannot be merged into a part with a graph.

A chunk write to a namespace with no method row costs one cached state lookup, its copy
statement and its chunk statement; while the copy's gate is closed, one cached slot read
for each namespace it writes replaces the copy statement. A tag rewrite copies many
documents' chunks in one statement (`copy_revisions`), and their copy and index rows in
one more each. Retiring and deleting chunks write nothing to the index table.
"""

from __future__ import annotations

import asyncio
import logging
import math
import time
from collections.abc import AsyncIterator, Collection, Iterable, Sequence
from contextlib import asynccontextmanager
from datetime import datetime
from typing import TYPE_CHECKING, Any, cast

from server.core import ch, governance_journal, instances
from server.core.error_summary import error_summary
from server.core.errors import BackendUnavailableError
from server.core.logging_config import log_value
from server.core.single_flight import SingleFlight
from server.core.vectors.index import domain as index_domain
from server.core.vectors.index import ivf, methods
from server.core.vectors.index import state as index_state
from server.embedding import get_embedder
from server.erasure.app import saga_steps
from server.knowledge.app import ivf_routers
from server.knowledge.domain import vector_copy, vector_index
from server.knowledge.domain.vector_index import DOCUMENT_INDEX
from server.knowledge.store import chunks as chunks_repo
from server.knowledge.store import restore as restore_repo
from server.knowledge.store import vector_copy as vector_copy_repo
from server.knowledge.store import vector_index as vector_index_repo
from server.memory.app.provenance import writer_actor
from server.settings import settings

if TYPE_CHECKING:
    from server.knowledge.store.chunks import ChunkInsertRow

log = logging.getLogger(__name__)


# Set once this process has seen every live replica at the copy's migration: from then
# on a write that cannot confirm it refuses instead of leaving a chunk out of the copy.
_copy_seen_open = False
# The read of the replica list that the writes finding none share, and the last one: when
# it ended (monotonic) and the live rows it found, none when it failed. Kept here, not in
# the process's list (`instances.live_rows`), which every other gate reads.
_replica_reads: SingleFlight[None, None] = SingleFlight()
_own_read: tuple[float, list[dict[str, Any]]] = (-math.inf, [])


async def _copy_slot(org: str, namespace: str) -> str | None:
    """The namespace's copy slot value: present once its copy has been started, `ready`
    once the copy holds a row for each chunk row with a vector; '' for none, None when
    the state cannot be read."""
    values = await index_state.slot_values(DOCUMENT_INDEX, org)
    return None if values is None else values.get((namespace, methods.COPY_SLOT), "")


async def _replicas_at_copy() -> bool:
    """Whether every live replica runs the copy's migration
    (`instances.every_live_replica_at`). A process whose heartbeat holds no read of the
    replica list inside the live window reads it here, for its writes alone: a workers
    child writes no instance row and reads none, and a server whose last heartbeat read
    failed has none. A read answers for one heartbeat interval, as a heartbeat read does,
    and a write joins the read in flight; after a read that failed or found no live
    replica the answer is no until the next one."""
    live = instances.live_rows() or _own_rows()
    if not live and (
        _replica_reads.running(None) is not None
        or time.monotonic() - _own_read[0] >= settings.instance_heartbeat_seconds
    ):
        await _replica_reads.run(None, _read_replicas)
        live = _own_rows()
    return instances.every_live_replica_at(vector_copy.COPY_MIGRATION, live)


def _own_rows() -> list[dict[str, Any]]:
    """The live rows of this process's own read for one heartbeat interval after it
    ended: the next read is due then."""
    ended, rows = _own_read
    return rows if time.monotonic() - ended < settings.instance_heartbeat_seconds else []


async def _read_replicas() -> None:
    global _own_read
    try:
        rows = await instances.read_live(ch.get_client(), cache=False)
    except Exception as e:  # noqa: BLE001 — an unread replica list keeps the gate closed
        log.warning("knowledge write: the replica list was not read: %s", error_summary(e))
        rows = []
    _own_read = (time.monotonic(), rows)


async def _copy_on(scopes: Iterable[tuple[str, str]]) -> bool:
    """Whether a write to these (org, namespace) scopes takes copy rows: every live
    replica runs the copy's migration (`_replicas_at_copy`). Where that cannot be
    confirmed, a write refuses with a retryable 503 once this process has seen it, or
    once a scope's copy has been started or its state cannot be read: such a copy is to
    hold every chunk. Every scope is checked before any statement, so a refusal writes
    nothing."""
    global _copy_seen_open
    if await _replicas_at_copy():
        _copy_seen_open = True
        return True
    asked = sorted(set(scopes))
    if not _copy_seen_open and not await _any_copy_started(asked):
        return False
    log.warning(
        "knowledge write refused: the vector copy of %s needs every replica at its "
        "migration, which is not confirmed",
        log_value(sorted({ns for _, ns in asked})),
    )
    raise BackendUnavailableError(vector_copy.COPY_NOT_WRITTEN, operation="knowledge.vector_copy")


async def _any_copy_started(scopes: Sequence[tuple[str, str]]) -> bool:
    """Whether the copy of one of these (org, namespace) scopes has started, or its state
    cannot be read."""
    for org, namespace in scopes:
        if await _copy_slot(org, namespace) != "":  # a slot value, or None: unreadable
            return True
    return False


@asynccontextmanager
async def _copy_write(namespaces: Collection[str]) -> AsyncIterator[None]:
    """A failed copy statement answers a retryable 503 before anything else is written;
    the log names every namespace the statement wrote."""
    try:
        yield
    except Exception as e:
        log.warning(
            "knowledge write: the vector copy of %s was not written: %s",
            log_value(sorted(namespaces)),
            error_summary(e),
        )
        raise BackendUnavailableError(
            vector_copy.COPY_NOT_WRITTEN, operation="knowledge.vector_copy"
        ) from e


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


async def _assigned(rows: list[ChunkInsertRow]) -> dict[tuple[str, str, str], ivf.Assigned]:
    """The cluster of each row that carries a vector, for each (org, namespace, model)
    of the batch with a serving centroid generation (`ivf_routers.centroids`). The
    assignment is matrix products over every centroid, so it runs off the event loop.
    Any other row goes into the fresh tier, which every read probes."""
    groups: dict[tuple[str, str, str], list[ChunkInsertRow]] = {}
    for r in rows:
        if vector_copy.carries_vector(r):
            groups.setdefault(vector_copy.cluster_key(r), []).append(r)
    out: dict[tuple[str, str, str], ivf.Assigned] = {}
    for (org, namespace, model), group in groups.items():
        cents = await ivf_routers.centroids(org, namespace, model)
        if cents is None:
            continue
        cids = await asyncio.to_thread(ivf.assign_rows, [r["embedding"] for r in group], cents)
        out[(org, namespace, model)] = ivf.Assigned(cids, cents.band)
    return out


async def insert_chunks(rows: list[ChunkInsertRow]) -> int:
    """Insert a chunk batch: first its copy rows, none of a derived shadow's, each with its
    cluster in a clustered namespace (`_assigned`), then the index rows of its namespaces
    whose method is `hnsw` (the rows of the serving document model, at the width the
    index is declared for), then the chunks."""
    if not rows:
        return 0
    copied = [r for r in rows if vector_copy.holds(r["namespace"])]
    if copied and await _copy_on((r["org"], r["namespace"]) for r in copied):
        copies = vector_copy.copy_rows(copied, clusters=await _assigned(copied))
        if copies:
            async with _copy_write({c["namespace"] for c in copies}):
                await vector_copy_repo.insert_copy_rows(copies)
    index_rows: list[dict[str, Any]] = []
    # The org and namespace of the batch's own rows, never a caller's value.
    for org in sorted({r["org"] for r in rows}):
        namespaces = await index_state.indexed_namespaces(DOCUMENT_INDEX, org)
        if not namespaces:
            continue
        index_rows += vector_index.index_rows(
            # A hidden chunk takes no index row (`vector_index._INDEXABLE`).
            (cast("dict[str, Any]", r) for r in rows if r["org"] == org and not r.get("hidden")),
            namespaces=namespaces,
            model=get_embedder().model_name,
            width=await index_state.index_width(DOCUMENT_INDEX, org),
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
    flags: chunks_repo.ChunkFlags | None = None,
) -> bool:
    """A move's copy of a document's chunks into `to_namespace`, or a revision's chunks
    re-flagged with `flags` (`chunks.copy_revision`): its copy rows first, then its
    index rows when that namespace's method is `hnsw`. Whether every chunk landed."""
    stamp = await _target_stamp(org, to_namespace)
    if vector_copy.holds(to_namespace) and await _copy_on([(org, to_namespace)]):
        async with _copy_write([to_namespace]):
            await vector_copy_repo.copy_revision_rows(
                org,
                namespace,
                source_uri,
                revision=revision,
                upto_version=upto_version,
                to_namespace=to_namespace,
                to_version=to_version,
                stamp=stamp,
                flags=flags,
            )
    width = await _width_of_index(org, to_namespace)
    if width:
        shown = (
            None
            if flags is None
            else [i for i, h in zip(flags.idx, flags.hidden, strict=True) if not h]
        )
        async with _index_write(to_namespace):
            await vector_index_repo.copy_revision_rows(
                org,
                namespace,
                source_uri,
                revision=revision,
                upto_version=upto_version,
                to_namespace=to_namespace,
                to_version=to_version,
                model=get_embedder().model_name,
                dim=width,
                shown=shown,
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
        stamp=stamp,
        flags=flags,
    )


async def copy_revisions(
    org: str, namespace: str, moves: Sequence[chunks_repo.RevisionMove]
) -> bool:
    """A tag rewrite's copy of many documents' chunks to their new versions with their new
    tags (`chunks.copy_revisions`): their copy rows first, then their index rows when the
    namespace's method is `hnsw`. Whether every chunk landed."""
    if not moves:
        return True
    stamp = await _target_stamp(org, namespace)
    if vector_copy.holds(namespace) and await _copy_on([(org, namespace)]):
        async with _copy_write([namespace]):
            await vector_copy_repo.copy_revisions_rows(org, namespace, moves, stamp=stamp)
    width = await _width_of_index(org, namespace)
    if width:
        async with _index_write(namespace):
            await vector_index_repo.copy_revisions_rows(
                org, namespace, moves, model=get_embedder().model_name, dim=width
            )
    return await chunks_repo.copy_revisions(org, namespace, moves, stamp=stamp)


async def unretire(
    org: str, namespace: str, source_uri: str, versions: Sequence[int], at: datetime
) -> None:
    """A restore's un-retirement of a document's ingestions (`restore.unretire`), their
    index rows filled first when the namespace's method is `hnsw`. Their copy rows were
    kept when they were retired."""
    width = await _width_of_index(org, namespace)
    if width:
        async with _index_write(namespace):
            await vector_index_repo.fill_versions(
                org, namespace, source_uri, versions, model=get_embedder().model_name, dim=width
            )
    await restore_repo.unretire(org, namespace, source_uri, versions, at)


async def _target_stamp(org: str, namespace: str) -> tuple[int, int, int]:
    """The retention stamps (`retention_days`, `org_retention_days`, `warm_days`) of the
    rows a copy writes into the namespace: its copy rows' and its chunks'."""
    from server.identity.app import retention_stamp

    stamped = (await retention_stamp.stamps({(org, namespace)}))[(org, namespace)]
    return stamped.retention_days, stamped.org_retention_days, stamped.warm_days


async def _width_of_index(org: str, namespace: str) -> int:
    """The vector width the namespace's index rows have; 0 when the namespace takes
    none: its method is not `hnsw`, or the table holds no index."""
    if namespace not in await index_state.indexed_namespaces(DOCUMENT_INDEX, org):
        return 0
    return await index_state.index_width(DOCUMENT_INDEX, org)


async def _state_without_index(org: str, namespace: str) -> list[dict[str, Any]] | None:
    """The org's state rows, read now, when they show no `hnsw` method for the
    namespace. None when they show one or cannot be read: only a state that was read
    says a namespace has no index."""
    rows = await index_state.state_rows(DOCUMENT_INDEX, org, fresh=True)
    if rows is None or namespace in index_domain.indexed_namespaces(rows):
        return None
    return rows


async def reset_after_erasure(org: str, namespace: str) -> None:
    """Remove the vector a write that raced an erasure put in the index table, which
    the erasure's own step may have run too early to remove. The state is read now,
    not from the cache the write used. A namespace whose method is `hnsw` is asked to
    build its index again, and so is one whose state cannot be read. A namespace with
    no index (the erasure deleted its state, or its method was turned off and the
    build has dropped the index) loses its partitions of the index table: no search
    reads them, and no build would empty them. The state is read once more after that
    drop: a method turned on while it ran makes what it removed the rows of an index,
    which is then asked to be built again. A namespace whose method was turned off and
    whose index the build has still to drop keeps its rows for that drop: a search
    that read the method as `hnsw` may still read the index, and the build drops it
    once none does. It is asked to be built again all the same: a method turned on
    again before that drop would leave the build a `ready` row to vouch for, and the
    reset makes it begin from an empty partition. Never raises: the write it follows
    has its own answer, and the erasure's step resets the index too."""
    try:
        rows = await _state_without_index(org, namespace)
        if rows is not None and not index_domain.drop_to_come(rows, namespace):
            # The namespace has no index, so no search reads these partitions. An erasure
            # the write raced recorded their removal; a caller that could not read the
            # waiting erasures only presumes one.
            with governance_journal.not_journalled("erasure.fence"):
                await saga_steps.drop_chunk_vectors_without_index(org, namespace)
            if await _state_without_index(org, namespace) is not None:
                return
        await index_state.request_reset(
            DOCUMENT_INDEX,
            org,
            [namespace],
            index_domain.RESET_ERASURE,
            actor=writer_actor("process:knowledge-write"),
        )
    except Exception as e:  # noqa: BLE001 — the write's own answer stands, not this
        log.error(
            "knowledge write: the index rows of an erased write stay in %s: %s",
            log_value(namespace),
            error_summary(e),
        )

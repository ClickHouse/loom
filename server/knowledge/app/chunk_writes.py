"""Every statement that makes a chunk live writes its vector copy row and its index row
first.

Each chunk row no erasure stamped, of a model the copies are for, whose write carried a
vector the copy can hold, though the row may store it empty, has a row in
`loom.chunk_ivf`, the narrow coded copy of its vector
(`server/knowledge/domain/vector_copy.py`, which says when a copy is complete), whatever
its namespace's search method, a derived shadow's too. A namespace whose document graph
is asked for (its method is `hnsw`, or it follows the class default `hnsw` and a set or
the build's discovery queued its graph: `domain.asks_graph`) also has a row in its graph
table for each live chunk of the serving model once its build has begun: the one of the
four document graph tables its index was placed in, `loom.chunk_vectors` for an index
with no graph slot (`index_state.copy_tables`). A live chunk with no copy or index row is
a chunk a read of those tables misses, so the order is fixed here, for the three ways a
chunk becomes live: a batch insert, a copy (a move's, a re-flag's or a tag rewrite's)
and a restore. The copy row goes in first, then the index row, and the failure of either
is the write's failure, before `loom.chunks` holds anything. A chunk statement that
fails after them leaves rows with no live chunk, which no read returns. A namespace
whose build has not begun (no `build` row, `off`, `queued`, or held before it was placed
in a graph table) takes no index row: the build drops the namespace's partitions of
every graph table when it begins, and its walk copies what was written before, so a held
build adds no partition to any table.

A row of a namespace with a serving centroid generation takes its cluster, assigned by
the process's cached centroids; any other row the fresh tier (`cid` 0), which every read
probes, so a row is found by the first read after its write either way.

A row of an access mirror carries the access set of its document's list in `set_id`,
the key range a reader's search of the mirror reads, once the sets are kept
(`mirror_access_sets.kept`); a write that names no list, or one before then, leaves set
0, which every such read includes, for a sync turn's audit to stamp. A row of a derived
shadow carries its chunk's label set there, and a copy into a shadow stamps the label set
of the rows it copies (`vi.copy_set_id`).

Every write takes its copy rows, with no gate but a derived shadow's: the runner applies
the migration `VECTORS_IN_COPY_MIGRATION` only after it completed every copy no back-fill
had (`vector_copy`), and the build before this one, which serves beside it during a
rolling upgrade, erases the copy too. That build writes a shadow's chunks with no copy
row, and ranks a shadow's copy rows beside its chunks, so a write copies a shadow's
chunks only once every live replica runs `SHADOW_COPY_MIGRATION` (`shadow_copied`), and
the shadow's fill copies the chunks written before (`shadow_copy`); a write to a shadow
while the replicas cannot be read stores nothing and answers a retryable 503. A restore
writes no copy row: the copy keeps the rows of retired versions.

Once every live replica of every deployment runs `VECTORS_IN_COPY_MIGRATION`
(`vectors_dropped`), a chunk of a namespace that drops its vector
(`vector_copy.drops_vector`) is stored with an empty vector beside its real width: its copy
row, written first, holds the vector, and so does its index row. A copy of chunks (a
move's, a re-flag's or a tag rewrite's) takes the vectors of its copy and index rows from
the copy rows of the chunks it copies, and leaves them out of the chunks it writes.

An index row has the width the table's index is declared for. Where the serving model
has another width, as on a plain deployment whose model was chosen at another width
than the configured one until its next embedding rebuild, a write takes no index row:
a part that holds a vector of another width cannot be merged into a part with a graph.

A chunk write to a namespace with no method row costs one cached state lookup, its copy
statement and its chunk statement. A tag rewrite copies many documents' chunks in one
statement (`copy_revisions`), and their copy and index rows in one more each. Retiring
and deleting chunks write nothing to the index table.

An index row carries its chunk's `created_at` and retention stamps, so the two expire
together: a copy gives its three statements one time and the target's stamps.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncIterator, Collection, Mapping, Sequence
from contextlib import asynccontextmanager
from datetime import datetime
from typing import TYPE_CHECKING, Any, cast

from server.core import governance_journal, instances, naming
from server.core.datetimes import naive_utc_now_seconds
from server.core.error_summary import error_summary
from server.core.errors import BackendUnavailableError
from server.core.logging_config import log_value
from server.core.vectors.index import domain as index_domain
from server.core.vectors.index import ivf
from server.core.vectors.index import state as index_state
from server.embedding import get_embedder
from server.erasure.app import saga_steps
from server.identity.app import retention_stamp
from server.knowledge.app import ivf_routers, mirror_access_sets
from server.knowledge.domain import vector_copy, vector_index
from server.knowledge.domain.vector_index import DOCUMENT_INDEX
from server.knowledge.store import chunks as chunks_repo
from server.knowledge.store import restore as restore_repo
from server.knowledge.store import vector_copy as vector_copy_repo
from server.knowledge.store import vector_index as vector_index_repo
from server.memory.app.provenance import writer_actor

if TYPE_CHECKING:
    from server.core.repo_base import _CHClient
    from server.knowledge.store.chunks import ChunkInsertRow

log = logging.getLogger(__name__)


async def vectors_dropped() -> bool:
    """Whether a chunk of a namespace that drops its vector (`vector_copy.drops_vector`)
    is stored without it: every live replica of every deployment runs
    `VECTORS_IN_COPY_MIGRATION`, so none reads the chunks' vectors. The answer is kept
    `instances.FLEET_CACHE_S`, so writes read the fleet once a period, and a replica of an
    older build that comes back closes it again; a fleet that cannot be read is closed,
    which only stores bytes."""
    return await instances.fleet_at_cached(vector_copy.VECTORS_IN_COPY_MIGRATION)


async def shadow_copied() -> bool:
    """Whether a write copies a derived shadow's chunks: every live replica of every
    deployment runs `SHADOW_COPY_MIGRATION`, so none ranks a shadow's copy rows beside its
    chunks. Kept `instances.FLEET_CACHE_S`, as `vectors_dropped`. A fleet that cannot be
    read raises: a chunk written then with no copy row would be missing from a filled
    shadow's copy, which the fill walks again only after a process below the migration
    beat (`shadow_copy.stale`)."""
    copied = await instances.fleet_state_cached(vector_copy.SHADOW_COPY_MIGRATION)
    if copied is None:
        raise RuntimeError("the schema versions of the live replicas could not be read")
    return copied


async def _takes_copy(namespace: str) -> bool:
    """Whether a write to `namespace` takes its copy rows: every namespace's, a derived
    shadow's once `shadow_copied`, whose failure fails the write as a failed copy
    statement does (`_copy_write`)."""
    if not naming.is_shadow(namespace):
        return True
    async with _copy_write([namespace]):
        return await shadow_copied()


@asynccontextmanager
async def _copy_write(namespaces: Collection[str]) -> AsyncIterator[None]:
    """A failed copy statement, or a failed read of whether a shadow takes one
    (`_takes_copy`), answers a retryable 503 before anything else is written; the log
    names every namespace the statement wrote."""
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


async def insert_chunks(
    rows: list[ChunkInsertRow], *, lists: Mapping[mirror_access_sets.Address, str] | None = None
) -> int:
    """Insert a chunk batch: first its copy rows (`_takes_copy`), each with its cluster in
    a clustered namespace (`_assigned`), in an access mirror the access set of the list
    `lists` gives its document by (org, namespace, source_uri), whose set row goes in
    before it, and in a derived shadow its label set; then the index rows of its
    namespaces whose index takes rows, each into its graph table
    (`index_state.copy_tables`: the rows of the serving document model, at the width the
    index is declared for), then the chunks, each copied one without its vector once the
    fleet stores none (`vectors_dropped`)."""
    if not rows:
        return 0
    taken = {ns: await _takes_copy(ns) for ns in {r["namespace"] for r in rows}}
    copied = [r for r in rows if taken[r["namespace"]]]
    if copied:
        sets = await mirror_access_sets.copy_sets(copied, lists or {})
        copies = vector_copy.copy_rows(
            copied,
            clusters=await _assigned(copied),
            sets={at: set_id for at, (set_id, _keys) in sets.items()},
        )
        if copies:
            async with _copy_write({c["namespace"] for c in copies}):
                await mirror_access_sets.ensure(sets)
                await vector_copy_repo.insert_copy_rows(copies)
    by_table: dict[str, list[dict[str, Any]]] = {}
    # The org and namespace of the batch's own rows, never a caller's value.
    for org in sorted({r["org"] for r in rows}):
        tables = await index_state.copy_tables(DOCUMENT_INDEX, org)
        if not tables:
            continue
        for row in vector_index.index_rows(
            # A hidden chunk takes no index row (`vector_index._INDEXABLE`).
            (cast("dict[str, Any]", r) for r in rows if r["org"] == org and not r.get("hidden")),
            namespaces=tables.keys(),
            model=get_embedder().model_name,
            width=await index_state.index_width(DOCUMENT_INDEX, org),
        ):
            by_table.setdefault(tables[row["namespace"]], []).append(row)
    for table, index_rows in sorted(by_table.items()):
        async with _index_write(index_rows[0]["namespace"]):
            await vector_index_repo.insert_index_rows(index_rows, table=table)
    if any(vector_copy.drops_vector(r["namespace"]) for r in copied) and await vectors_dropped():
        # The copy row holds the vector; the width stays the vector's. The caller's rows
        # keep theirs, so a retry of the write takes its copy rows again.
        rows = [
            cast("ChunkInsertRow", {**r, "embedding": []})
            if vector_copy.drops_vector(r["namespace"]) and vector_copy.carries_vector(r)
            else r
            for r in rows
        ]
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
    labels: tuple[int, Sequence[str]] | None = None,
) -> bool:
    """A move's copy of a document's chunks into `to_namespace`, or a revision's chunks
    re-flagged with `flags` or relabelled with `labels` (`chunks.copy_revision`): its copy
    rows first (`_takes_copy`), then its index rows when that namespace's method is
    `hnsw`, then the chunks, without their vectors once the fleet stores none
    (`vectors_dropped`). Whether every chunk landed."""
    stamp, created_at = await _copy_stamp(org, to_namespace)
    if await _takes_copy(to_namespace):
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
                created_at=created_at,
                flags=flags,
                labels=labels,
            )
    if (index := await _index_of(org, to_namespace)) is not None:
        width, table = index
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
                stamp=stamp,
                created_at=created_at,
                shown=shown,
                table=table,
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
        created_at=created_at,
        flags=flags,
        labels=labels,
        drop_vector=await _drops(to_namespace),
    )


async def copy_revisions(
    org: str, namespace: str, moves: Sequence[chunks_repo.RevisionMove]
) -> bool:
    """A tag rewrite's copy of many documents' chunks to their new versions with their new
    tags (`chunks.copy_revisions`): their copy rows first (`_takes_copy`), then their index
    rows when the namespace's method is `hnsw`, then the chunks, without their vectors
    once the fleet stores none (`vectors_dropped`). Whether every chunk landed."""
    if not moves:
        return True
    stamp, created_at = await _copy_stamp(org, namespace)
    if await _takes_copy(namespace):
        async with _copy_write([namespace]):
            await vector_copy_repo.copy_revisions_rows(
                org, namespace, moves, stamp=stamp, created_at=created_at
            )
    if (index := await _index_of(org, namespace)) is not None:
        width, table = index
        async with _index_write(namespace):
            await vector_index_repo.copy_revisions_rows(
                org,
                namespace,
                moves,
                model=get_embedder().model_name,
                dim=width,
                stamp=stamp,
                created_at=created_at,
                table=table,
            )
    return await chunks_repo.copy_revisions(
        org,
        namespace,
        moves,
        stamp=stamp,
        created_at=created_at,
        drop_vector=await _drops(namespace),
    )


async def _drops(namespace: str) -> bool:
    """Whether a chunk written to `namespace` now stores no vector: the namespace drops
    it (`vector_copy.drops_vector`) and the fleet stores none (`vectors_dropped`)."""
    return vector_copy.drops_vector(namespace) and await vectors_dropped()


async def unretire(
    org: str, namespace: str, source_uri: str, versions: Sequence[int], at: datetime
) -> None:
    """A restore's un-retirement of a document's ingestions (`restore.unretire`), their
    index rows filled first when the namespace's method is `hnsw`: of the chunks not
    past their expiry, as a build fills them. Their copy rows were kept when they were
    retired."""
    if (index := await _index_of(org, namespace)) is not None:
        width, table = index
        scope = (org, namespace)
        days = await retention_stamp.index_ttl_days(table, {scope})
        async with _index_write(namespace):
            await vector_index_repo.fill_versions(
                org,
                namespace,
                source_uri,
                versions,
                model=get_embedder().model_name,
                dim=width,
                days=days[scope],
                table=table,
            )
    await restore_repo.unretire(org, namespace, source_uri, versions, at)


async def carry_retirements(embedding_model: str, *, ch: _CHClient | None = None) -> None:
    """An embedding rebuild's carry of every retirement to its target's label
    (`chunks_repo.carry_retirements`), sent before the publication's first rename: the
    tables renamed in hold a retired version's chunk rows and copy rows under that label,
    so no read finds one live between a rename and its retirement. As any retirement, it
    writes no copy row and no index row."""
    await chunks_repo.carry_retirements(embedding_model, ch=ch)


async def _copy_stamp(org: str, namespace: str) -> tuple[tuple[int, int, int], datetime]:
    """What a copy into `namespace` gives every row it writes, its copy rows, index rows
    and chunks: the namespace's retention stamps (`retention_days`, `org_retention_days`,
    `warm_days`) and one time, to the second, so the three cross their expiry together."""
    found = (await retention_stamp.stamps({(org, namespace)}))[(org, namespace)]
    stamp = (found.retention_days, found.org_retention_days, found.warm_days)
    return stamp, naive_utc_now_seconds()


async def _index_of(org: str, namespace: str) -> tuple[int, str] | None:
    """The vector width the namespace's index rows have and the graph table they go to
    (`index_state.copy_tables`); None when the namespace takes none: no graph is asked
    for, its build has not begun, or the table holds no index."""
    table = (await index_state.copy_tables(DOCUMENT_INDEX, org)).get(namespace)
    if table is None:
        return None
    width = await index_state.index_width(DOCUMENT_INDEX, org)
    return (width, table) if width else None


async def _state_without_index(org: str, namespace: str) -> list[dict[str, Any]] | None:
    """The org's state rows, read now, when they show no index of the namespace that
    takes rows: no graph asked for, and no `build` row that keeps a graph serving
    (`index_domain.indexed_namespaces`). None when they show one or cannot be read:
    only a state that was read says a namespace has no index."""
    rows = await index_state.state_rows(DOCUMENT_INDEX, org, fresh=True)
    if rows is None or namespace in index_domain.indexed_namespaces(rows, DOCUMENT_INDEX):
        return None
    return rows


async def reset_after_erasure(org: str, namespace: str) -> None:
    """Remove the vector a write that raced an erasure put in the index table, which
    the erasure's own step may have run too early to remove. The state is read now,
    not from the cache the write used. A namespace whose index takes rows is asked to
    build its index again, and so is one whose state cannot be read. A namespace with
    no index (the erasure deleted its state, or its method was turned off and the
    build has dropped the index) loses its partitions of the index table: no search
    reads them, and no build would empty them. The state is read once more after that
    drop: a method turned on while it ran makes what it removed the rows of an index,
    which is then asked to be built again. A namespace whose index the build has still
    to drop keeps its rows for that drop: a search that read the graph as asked for may
    still read the index, and the build drops it once none does. One whose method was
    turned off is asked to be built again all the same: a method turned on again before
    that drop would leave the build a `ready` row to vouch for, and the reset makes it
    begin from an empty partition. One with no override is not: a reset beside the
    build row a pass wrote behind an erasure of its state would ask for that graph
    again, and a set or the build's discovery that asks for it writes a reset of its
    own. Never raises: the write it follows has its own answer, and the erasure's step
    resets the index too."""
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
        elif rows is not None and not index_domain.overridden(rows, namespace):
            return  # the build drops the graph no one asks for (`disable`)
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

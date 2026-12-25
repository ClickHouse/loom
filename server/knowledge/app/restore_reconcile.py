"""The knowledge plane's part of `loom reconcile` (`server/cli/restore.py`): after a
ClickHouse restore, every document head ClickHouse lost is owed again, held parked until
the erasures ran, then released for publication. After a Postgres restore, each source a
person changed past the point is asked for a full listing, and the head of each document
whose privacy removal record reads `purged` is deleted; the holds after a ClickHouse
restore leave such a head out, and its publication parks a delivery of such a document
unsent (`pg_delivery.publish_due`). A head or a delivery that carries another document
id than the record names, above the version of the head the removal read (the record's
`removed_version`), is not the purged document's by that record: the head is kept and
held, and the delivery is sent. A delivery that carries
`pg_documents.PURGED_NOT_PUBLISHED` is left as it is by the holds, and a publication
that claims it parks it again. After a restore of either store, every document
vector index is built again."""

from __future__ import annotations

import logging
from collections.abc import Mapping, Sequence
from datetime import datetime
from typing import Any, NamedTuple

from server.core.ch import decision_reads, sequential_reads
from server.core.vectors.index import domain as vi
from server.core.vectors.index import state as index_state
from server.knowledge.app import sources as source_ops
from server.knowledge.app.removal_audit import address_sha256
from server.knowledge.domain.sources import is_assigned, is_worker_source
from server.knowledge.domain.vector_index import DOCUMENT_INDEX
from server.knowledge.store import document_removals, pg_datasets, pg_documents
from server.knowledge.store import sources as source_store
from server.memory.domain.provenance import cli_actor

log = logging.getLogger(__name__)


Key = tuple[str, str, str]  # (org, namespace, source_uri)


async def hold(after: datetime, ch: Any, *, page: int = 2000) -> int:
    """Owe again every knowledge head committed after `after`, held parked; returns how
    many. The head of a document whose privacy removal record reads `purged` is left as
    it is (`purged_heads`), read a page of those heads at a time. A delivery parked with
    `pg_documents.PURGED_NOT_PUBLISHED` is left as it is, and its head is not counted."""
    purged: list[Key] = []
    at: Key | None = None
    while heads := await pg_documents.head_page(at, page, committed_after=after):
        keys = [(h["org"], h["namespace"], h["source_uri"]) for h in heads]
        purged += sorted(await purged_heads(ch, keys))
        at = keys[-1]
    return await pg_documents.hold_for_republish(after, purged)


async def hold_documents_behind(ch: Any, *, page: int = 2000) -> int:
    """Every Postgres document head ClickHouse holds at an older version, or not at all,
    owed again and held, a page at a time; returns how many. The head of a document
    whose privacy removal record reads `purged` is left as it is (`purged_heads`). A
    delivery parked with `pg_documents.PURGED_NOT_PUBLISHED` is left as it is, and its
    head is not counted."""
    held = 0
    after: tuple[str, str, str] | None = None
    while True:
        heads = await pg_documents.head_page(after, page)
        if not heads:
            return held
        keys = [(h["org"], h["namespace"], h["source_uri"]) for h in heads]
        published = await _newest_versions(ch, keys)
        behind = [
            k for h, k in zip(heads, keys, strict=True) if published.get(k, -1) < int(h["version"])
        ]
        # Fail closed at the publication: the head of a purged document is never held.
        purged = await purged_heads(ch, behind)
        held += await pg_documents.hold_heads([k for k in behind if k not in purged])
        after = keys[-1]


async def _newest_versions(ch: Any, keys: Sequence[Key]) -> dict[Key, int]:
    """The newest version ClickHouse holds of each document of `keys`, as key to version;
    a document it holds no row of is not answered."""
    rows = await ch.query_all(
        "SELECT org, namespace, source_uri, max(version) AS v FROM loom.documents "
        "WHERE (org, namespace, source_uri) IN {keys:Array(Tuple(String, String, String))} "
        "GROUP BY org, namespace, source_uri",
        params={"keys": list(keys)},
    )
    return {(r["org"], r["namespace"], r["source_uri"]): int(r["v"]) for r in rows}


async def _unpublished(ch: Any, versions: Mapping[Key, int]) -> set[Key]:
    """The heads of `versions` (key to version) of which ClickHouse holds no row at or
    above that version, read with sequential consistency. A decision statement: a row it
    misses makes a published head the head of a purged document."""
    if not versions:
        return set()
    with sequential_reads(), decision_reads():
        newest = await _newest_versions(ch, sorted(versions))
    return {key for key, version in versions.items() if newest.get(key, -1) < version}


class _Matched(NamedTuple):
    """A head a purged record matches (`_matched_by_purges`)."""

    version: int
    purged: bool  # the head of a purged document
    # purged, and matched by its commit time alone: at the address of a record that
    # holds no version, and no record names its id
    by_time: bool


async def _matched_by_purges(ch: Any, keys: Sequence[Key]) -> dict[Key, _Matched]:
    """Of the heads `keys`, each one a purged record matches, as key to its
    version and whether it is purged: a head that carries the document id a privacy
    removal record in state `purged` names at its address, or one committed before such a
    record entered that state (`pg_documents.purged_heads`). `purged` for a head the
    statement answers `named`, whatever ClickHouse holds: it carries the id, or it stands
    at or below the version of the head the removal read (the record's
    `removed_version`). A head that is `timed` and not `named`, at the address of a
    record that holds no version, is `purged` when ClickHouse holds no row of the address
    at or above its version (`_unpublished`), and is then `by_time` too: the purge kept
    every row of a document written between the removal and the purge, and a later write
    is published above it. Every other answered head was written above the version its
    record holds and is kept. One ClickHouse read of the records for the whole list
    (`document_removals.purges`), one Postgres read for each namespace a record names,
    then one ClickHouse read of the newest versions of the `timed` heads no record
    names."""
    uris = {(org, ns, address_sha256(uri)): uri for org, ns, uri in keys}
    by_namespace: dict[tuple[str, str], list[tuple[str, str, int, datetime]]] = {}
    for org, ns, address, doc_id, below, at in await document_removals.purges(list(uris), ch=ch):
        by_namespace.setdefault((org, ns), []).append((uris[org, ns, address], doc_id, below, at))
    found: dict[Key, tuple[int, bool, bool]] = {}
    for (org, ns), purged in by_namespace.items():
        heads = await pg_documents.purged_heads(org, ns, purged)
        found |= {(org, ns, uri): head for uri, head in heads.items()}
    unpublished = await _unpublished(
        ch, {key: version for key, (version, named, timed) in found.items() if timed and not named}
    )
    return {
        key: _Matched(version, named or key in unpublished, key in unpublished)
        for key, (version, named, _timed) in found.items()
    }


async def purged_heads(ch: Any, keys: Sequence[Key]) -> set[Key]:
    """The heads among `keys`, live or deleted, of documents whose privacy removal record
    reads `purged` (`_matched_by_purges`): a head that carries the document id such a
    record names at its address; one committed before the record entered that state at
    or below the version of the head the removal read; or, for a record that holds no
    version, one committed before it entered that state of which ClickHouse holds no row
    at or above its version. A document written at the address above the version the
    record holds is not one, and a document written again there since the purge carries
    another id and is committed later."""
    return {key for key, head in (await _matched_by_purges(ch, keys)).items() if head.purged}


# not a setting: the heads matched by their commit time alone that one run names one by
# one; it counts the rest
BY_TIME_NAMED = 20


class PurgedHeads(NamedTuple):
    """What `delete_purged_heads` found."""

    heads: int  # the heads of purged documents, deleted with `apply`
    # Of them, those their commit time alone matched, each at the address of a record
    # that holds no version, in key order: the first `BY_TIME_NAMED`, and how many more
    # there are.
    by_time: tuple[Key, ...]
    more_by_time: int


async def delete_purged_heads(ch: Any, *, apply: bool, page: int = 2000) -> PurgedHeads:
    """After a Postgres restore: each head, live or deleted, of a document whose privacy
    removal record reads `purged` (`purged_heads`), deleted with every delivery of its
    address and its source's content key and taken from the org's document count
    (`pg_documents.drop_purged`), a page of heads at a time. Under a head a record
    matches that is kept (one written above the version the record holds, or at the
    address of a record that holds none while ClickHouse holds a row at or above it), the
    deliveries of older versions, which the purge deleted, go. Each delete of a key marks
    its org owed a retirement of its wrap, which the key retirement worker runs. With
    `apply` False nothing is deleted. Returns the heads found, or with `apply` deleted,
    and of them the heads their commit time alone matched (`_matched_by_purges`), which
    the same read tells apart: at the address of a record that holds no version, the head
    of a document written between a removal and its purge, whose delivery ClickHouse has
    not taken, is one."""
    done = more = 0
    by_time: list[Key] = []
    after: Key | None = None
    while True:
        heads = await pg_documents.head_page(after, page)
        if not heads:
            break
        keys = [(h["org"], h["namespace"], h["source_uri"]) for h in heads]
        found = await _matched_by_purges(ch, keys)
        after = keys[-1]
        timed = sorted(key for key, head in found.items() if head.by_time)
        room = BY_TIME_NAMED - len(by_time)
        by_time += timed[:room]
        more += len(timed[room:])
        if not apply:
            done += sum(head.purged for head in found.values())
            continue
        # One past the version of a purged document's head; the version of a head kept.
        floors: dict[tuple[str, str], list[tuple[str, int]]] = {}
        for (org, ns, uri), head in found.items():
            floors.setdefault((org, ns), []).append((uri, head.version + head.purged))
        for (org, ns), below in floors.items():
            done += await pg_documents.drop_purged(org, ns, below)
    return PurgedHeads(done, tuple(by_time), more)


async def count_document_indexes() -> int:
    """How many document vector indexes `reset_document_indexes` asks to be built again: the
    namespaces whose method is `hnsw` or `ivf`."""
    states = await index_state.build_states(DOCUMENT_INDEX)
    return sum(state.method in (vi.HNSW, vi.IVF) for state in states)


async def reset_document_indexes() -> None:
    """Ask every document vector index, `hnsw` and `ivf`, to be built again, once the
    erasures ran again. Under the Postgres authority the index's state is in Postgres and
    its partitions and centroids in ClickHouse, so a restore of either leaves `ready` rows
    that vouch for partitions, or a generation, they no longer describe. The reset is
    written over an erasure's pending drop too (`pg_state.WRITE_RESTORE_RESET` says why);
    an open erasure's resumed step still finds the user's namespaces by the user's rows in
    `loom.chunk_vectors`, and those of the vector copy by the user's documents."""
    await index_state.request_restore_reset(DOCUMENT_INDEX, actor=cli_actor("reconcile"))


async def held_sources() -> list[dict[str, Any]]:
    """The held live heads (org, namespace, source_uri, and `uploaded` with the
    `original_filename` for a file knowledge.ingest stored): their documents are published
    again, but their chunks lived in ClickHouse alone, so those written after the point
    are gone until the source is re-chunked (`loom rechunk`), or an uploaded file, which
    the command skips, is ingested again."""
    return await pg_documents.held_sources()


async def dataset_sources_lost(after: datetime) -> list[dict[str, Any]]:
    """The sources (org, namespace, source_uri) whose Postgres catalog rows were written
    after `after`: a dataset's rows live in ClickHouse alone, so after a ClickHouse
    restore to before then some may be missing until the source's file is uploaded and
    ingested again."""
    return await pg_datasets.sources_written_since(int(after.timestamp() * 1e9))


async def publish_held(*, batch: int = 200, passes: int = 1000) -> int:
    """Release what the holds held and publish every knowledge delivery due, as the
    delivery worker would; returns the documents published (see the memory plane's). A
    delivery of a document whose privacy removal record reads `purged` is parked unsent,
    one that carries `pg_documents.PURGED_NOT_PUBLISHED` is parked again, and records
    that cannot be read raise (`pg_delivery.publish_due`)."""
    from server.knowledge.app.pg_delivery import publish_due

    await pg_documents.release_held()
    published = 0
    for _ in range(passes):
        claimed, sent, _failed = await publish_due(batch)
        published += sent
        if not claimed:
            return published
    log.warning("loom reconcile: knowledge deliveries still due after %d passes", passes)
    return published


async def request_full_listings(after: datetime, *, apply: bool, ch: Any) -> int:
    """After a Postgres restore, a full sync request for each active native or assigned
    source a ClickHouse row written at or after `after` names
    (`source_store.sources_changed_since`): what the row recorded survives in ClickHouse,
    while the full request recorded with it went with the restore. A request that
    already waits is kept. With `apply` False only counts them. The sources found, or
    with `apply` those asked: a source removed or added again since is not."""
    found = [
        src
        for src in await source_store.sources_changed_since(after, ch=ch)
        if not is_worker_source(src) or is_assigned(src)
    ]
    if not apply:
        return len(found)
    asked = 0
    for src in found:
        async with source_ops.sources_lease(src.org, src.namespace, ch=ch):
            with sequential_reads():
                fresh = await source_store.get_source(src.org, src.namespace, src.name, ch=ch)
            if fresh is not None and fresh.source_id == src.source_id:
                await source_ops.request_full_turn(fresh)
                asked += 1
    return asked

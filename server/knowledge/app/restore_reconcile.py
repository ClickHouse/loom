"""The knowledge plane's part of `loom reconcile` (`server/cli/restore.py`): after a
ClickHouse restore, every document head ClickHouse lost is owed again, held parked until
the erasures ran, then released for publication. After a Postgres restore, each source a
person changed past the point is asked for a full listing, and the head of each document
whose privacy removal record reads `purged` is deleted; the holds after a ClickHouse
restore leave such a head out. After a restore of either store, every document vector
index is built again."""

from __future__ import annotations

import logging
from collections.abc import Sequence
from datetime import datetime
from typing import Any

from server.core import key_rewrite
from server.core.ch import sequential_reads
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
    it is (`purged_heads`), read a page of those heads at a time."""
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
    whose privacy removal record reads `purged` is left as it is (`purged_heads`)."""
    held = 0
    after: tuple[str, str, str] | None = None
    while True:
        heads = await pg_documents.head_page(after, page)
        if not heads:
            return held
        keys = [(h["org"], h["namespace"], h["source_uri"]) for h in heads]
        rows = await ch.query_all(
            "SELECT org, namespace, source_uri, max(version) AS v FROM loom.documents "
            "WHERE (org, namespace, source_uri) IN {keys:Array(Tuple(String, String, String))} "
            "GROUP BY org, namespace, source_uri",
            params={"keys": keys},
        )
        published = {(r["org"], r["namespace"], r["source_uri"]): int(r["v"]) for r in rows}
        behind = [
            k for h, k in zip(heads, keys, strict=True) if published.get(k, -1) < int(h["version"])
        ]
        # Fail closed at the publication: the head of a purged document is never held.
        purged = await purged_heads(ch, behind)
        held += await pg_documents.hold_heads([k for k in behind if k not in purged])
        after = keys[-1]


async def _purged_by_namespace(
    ch: Any, keys: Sequence[Key]
) -> dict[tuple[str, str], list[tuple[str, str]]]:
    """For the heads `keys`, each (address, document id) a privacy removal record in state
    `purged` names at one of their addresses, by (org, namespace): one ClickHouse read for
    the whole list (`document_removals.purged_at`)."""
    uris = {(org, ns, address_sha256(uri)): uri for org, ns, uri in keys}
    out: dict[tuple[str, str], list[tuple[str, str]]] = {}
    for org, ns, address, doc_id in await document_removals.purged_at(list(uris), ch=ch):
        out.setdefault((org, ns), []).append((uris[org, ns, address], doc_id))
    return out


async def purged_heads(ch: Any, keys: Sequence[Key]) -> set[Key]:
    """The heads among `keys`, live or deleted, of documents whose privacy removal record
    reads `purged`: a head that carries the document id such a record names at its
    address. One written again at the address since carries another id. One ClickHouse
    read for the list, then one Postgres read for each namespace a record names."""
    found: set[Key] = set()
    for (org, ns), docs in (await _purged_by_namespace(ch, keys)).items():
        found |= {(org, ns, uri) for uri in await pg_documents.purged_heads(org, ns, docs)}
    return found


async def delete_purged_heads(ch: Any, *, apply: bool, page: int = 2000) -> int:
    """After a Postgres restore: each head, live or deleted, of a document whose privacy
    removal record reads `purged`, deleted with its deliveries and its source's content
    key and taken from the org's document count (`pg_documents.drop_purged`), a page of
    heads at a time; the key partition of each org a key went from is then rewritten.
    With `apply` False nothing is deleted. Returns the heads found, or with `apply`
    deleted."""
    done = 0
    rewrite: set[str] = set()
    after: Key | None = None
    while True:
        heads = await pg_documents.head_page(after, page)
        if not heads:
            break
        keys = [(h["org"], h["namespace"], h["source_uri"]) for h in heads]
        for (org, ns), docs in (await _purged_by_namespace(ch, keys)).items():
            if not apply:
                done += len(await pg_documents.purged_heads(org, ns, docs))
                continue
            dropped, key_went = await pg_documents.drop_purged(org, ns, docs)
            done += dropped
            if key_went:
                rewrite.add(org)
        after = keys[-1]
    for org in sorted(rewrite):
        await key_rewrite.rewrite(org)
    return done


async def count_document_indexes() -> int:
    """How many document vector indexes `reset_document_indexes` asks to be built again: the
    namespaces whose method is `hnsw`."""
    states = await index_state.build_states(DOCUMENT_INDEX)
    return sum(state.method == vi.HNSW for state in states)


async def reset_document_indexes() -> None:
    """Ask every document vector index to be built again, once the erasures ran again. Under
    the Postgres authority the index's state is in Postgres and its partitions in
    ClickHouse, so a restore of either leaves `ready` rows that vouch for partitions they no
    longer describe. The reset is written over an erasure's pending drop too
    (`pg_state.WRITE_RESTORE_RESET` says why); an open erasure's resumed drop still finds
    the user's namespaces by the user's rows in `loom.chunk_vectors`."""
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
    delivery worker would; returns the documents published (see the memory plane's)."""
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

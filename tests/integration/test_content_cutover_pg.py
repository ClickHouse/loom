"""The content tier's cutover copy on a Postgres database and content shards of the test's
own (LOOM_PG_DSN, LOOM_CH_*) (docs/architecture/content-shards.md#the-cutover-copy): an
org's documents as main keeps them, each chunk's vector in `loom.chunk_ivf` and none in its
chunk row, copied onto their shards and verified against main. Every retained version keeps
its content version as a head at epoch 0; a metadata edit's and a delete's heads hold the
chunks they kept, with their vectors; only live heads have code rows, and a live chunk main
never embedded is queued; a get serves the newest and an earlier revision's text, the
earlier one with the head's title and tags and its chunks' writer; the head's description
and change note are sealed in its `enc`, an earlier version's without the change note; a
tombstone the retired purge emptied and a head stored without a hash verify with main's
hash, and live heads whose chunks do not hold their text are left out with their earlier
versions and named in one refusal, which counts the names past the bound on listed names; a
mirrored copy in its namespace's mirror and an inactive source's document are sealed under
their own sources; the shard heads, the text and the source document reads answer as their
Postgres twins; the sync consumer's members read the same, a head with no source id left
out; a copy verified is not run again, one stopped before it verified copies again from the
start, one refused under one served model copies under the next, and one that built fewer
rows than main holds or a shard that holds other rows does not verify. The runner carries a
row of every per-document table, the catalog as Postgres serves it, the sealed originals,
the holds and a user erasure's wait of a populated cell, and drops and truncates only after
every shard's backup verified: a killed run resumes, copies started together copy once and
wait for the end, step 9 refuses before the copy ended for every org or with a shard with no
verified backup and is not held by a namespace made since, the namespaces owed a copy are
those main holds heads or sync members of, an org's namespaces are found by one primary key
probe a namespace, a run after the copy ended copies nothing and its step 9 refuses them
while the served writes and a namespace made on its shard since keep their rows, a user's, a
namespace's and a label reach's erasure waiting on a hold are carried with their scopes and
the versions they end, and finished by the shard's release leg once the hold is released,
which leaves a version written on the shard since; a user's or a namespace's wait on a
released hold or on no hold has its erasure's steps run on main by the cell's release before
the copy, which copies the namespace without the document, and a speaker erasure's wait or a
label reach's drafts wait on a released hold is handed to its scope's runner, while such a
wait on an active hold, or one that names no hold on a held document, refuses its namespace
before it is placed, and one whose runner fails is refused as not finished, naming the
failure; the run's step 9 runs the cell's release before its settle and its drop, which ends
main's copy of a document a row that names no hold made since the copy names; the cutover
check names the waits the copy refuses and those the release leg has not finished, no active
pooled shard, a batch log without replicas and an unset writer port, and nothing once they
are cleared; a ClickHouse-only cell keeps its rows, and a shard lost before its backup
verified, found by a connected process or one that connects first, is rebuilt from main's
tables with what was written since replayed, while a restore from its backup taken before
the copy ended is refused. A hold that names a source has the key sealing its copied
document wrapped under the hold's key, and the key reads through that wrap once the source's
keys are deleted."""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import itertools
import json
import math
import time
import uuid
from collections.abc import AsyncIterator, Collection, Iterator, Mapping, Sequence
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import Any

import numpy as np
import pytest
from clickhouse_connect.driver.binding import quote_identifier

from server.auth.context import current_auth, set_current_auth
from server.auth.jwt import AuthInfo
from server.core import (
    ch,
    content_directory,
    content_keys,
    leases,
    pg,
    pg_cursors,
    shard_replaced_tables,
)
from server.core.content_backups import Backup, backup_name
from server.core.content_directory import Entry, Shard, ShardRefused
from server.core.datetimes import naive_utc_now_ms
from server.core.hashing import sha256_document_text
from server.core.listed_names import LISTED_BYTES, quoted_name, quoted_scope
from server.core.naming import is_mirror_name, new_mirror_name
from server.core.vectors.prefix import parse_prefix_label, project
from server.embedding import content as content_embedding
from server.erasure.app import hold_waits
from server.knowledge.api.models_knowledge import KnowledgeOutlineInput, KnowledgeOutlineOutput
from server.knowledge.app import (
    content_backups,
    content_cutover,
    content_cutover_check,
    content_cutover_run,
    content_erasure,
    content_holds,
    content_restore,
    content_search,
    document_reads,
    pg_serving,
    search,
    shard_reads,
    writer_client,
)
from server.knowledge.app import content_writer as cw
from server.knowledge.app.legal_holds import hold_row
from server.knowledge.app.search import ChunkHit, HybridSearchQuery
from server.knowledge.domain import content_batch as cb
from server.knowledge.domain import content_seal
from server.knowledge.domain.access_groups import list_group, namespace_group, principals
from server.knowledge.domain.access_list import AccessList, from_json, to_json
from server.knowledge.domain.chunking import Chunk, chunk_document
from server.knowledge.domain.content_batch import Op, Read
from server.knowledge.domain.content_postings import doc_key8
from server.knowledge.domain.content_seal import DIRECT, doc_address
from server.knowledge.domain.hidden_text import HiddenSpan, passage_sha256, spans_json
from server.knowledge.domain.legal_holds import Hold, Target
from server.knowledge.domain.sealed_documents import name_key_id
from server.knowledge.domain.segments import Segment
from server.knowledge.domain.sources import (
    SYNC_STATE_CONSUMER,
    SYNC_STATE_COPY,
    mirror_uri,
    source_id_tag,
    source_tag,
)
from server.knowledge.domain.vector_copy import copy_rows
from server.knowledge.store import (
    batch_logs,
    blobs,
    document_text,
    hold_keys,
    pg_blobs,
    pg_datasets,
    pg_documents,
    shard_documents,
    shard_heads,
    shard_segments,
    shard_sync,
    shard_writes,
    source_documents,
    source_keys,
)
from server.knowledge.store import content_backups as backup_store
from server.knowledge.store import content_cutover as store
from server.knowledge.store import datasets as dataset_store
from server.knowledge.store import legal_holds as hold_store
from server.memory.app import assistant_learnings, stack_knowledge
from server.memory.domain.assistant_rules import SOURCE_KIND as ASSISTANT_RULE_KIND
from server.memory.store import learnings
from server.operations.base import Role
from server.settings import settings
from tests.integration._content_shards import Shards, writer_shards
from tests.integration._pg_database import own_connection
from tests.integration._pg_plans import plan_nodes, record_statements
from tests.integration._resources import unique_org
from tests.unit.embedder_tokens import window_spec

pytestmark = pytest.mark.asyncio

NS = "docs"
WIKI, CRAWL, DRIVE = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
HIDDEN = "the vault code is 1234"
HIDDEN_SHA = passage_sha256(HIDDEN)
ACCESS = to_json(AccessList(emails=("ana@example.com",), checked_at="2026-01-02T03:04:05+00:00"))


@pytest.fixture
async def shards(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Shards]:
    async with writer_shards(monkeypatch) as found:
        content_search.reset()
        yield found


def _vector(seed: int) -> list[float]:
    rng = np.random.default_rng(seed)
    return [float(x) for x in rng.standard_normal(settings.embedding_dim)]


def _chunks(text: str) -> list[tuple[int, str]]:
    """The text's lines as chunks, each with where it starts."""
    out, at = [], 0
    for line in text.splitlines(keepends=True):
        out.append((at, line))
        at += len(line)
    return out


def _now() -> datetime:
    return datetime.now(UTC).replace(tzinfo=None, microsecond=0)


async def _document(org: str, ns: str, uri: str, version: int, text: str, **row: Any) -> None:
    """A `loom.documents` row of `uri` at `version` holding `text`."""
    await ch.get_client().insert(
        "documents",
        [
            {
                "org": org,
                "namespace": ns,
                "source_uri": uri,
                "version": version,
                "content": text,
                **row,
            }
        ],
    )


async def _main_version(
    org: str,
    uri: str,
    version: int,
    text: str,
    *,
    revision: int,
    hidden: str = "",
    ns: str = NS,
    **who: str,
) -> None:
    """One version of `uri` as main keeps it: its `loom.documents` row, with the title its
    head holds by default (`_main_head`), and its chunks (`_main_chunks`), both of the
    writer `who` names, if any."""
    spans = []
    if hidden and hidden in text:
        start = text.index(hidden)
        spans = [HiddenSpan(passage_sha256(hidden), "secret", "", start, start + len(hidden))]
    hidden_json = spans_json(spans, checked=False)
    row = {"hidden_json": hidden_json, "revision": revision, "title": f"title of {uri}"}
    await _document(org, ns, uri, version, text, **row, **who)
    await _main_chunks(org, uri, version, text, revision=revision, hidden=hidden, ns=ns, who=who)


async def _main_chunks(
    org: str,
    uri: str,
    version: int,
    text: str,
    *,
    revision: int,
    hidden: str = "",
    ns: str = NS,
    model: str = "",
    embedded: bool = True,
    unembedded: Collection[int] = (),
    who: Mapping[str, str] | None = None,
    cut: Sequence[Chunk] = (),
) -> None:
    """The chunks main keeps of `text` at `version` of `uri`, one a line or those the
    chunker `cut` with its metadata, under `model` (the served model for ''), written by
    importer/ana unless `who` names other columns: each chunk's vector in its
    `loom.chunk_ivf` row and, but in a mirror, none in the chunk row
    (`vector_copy.drops_vector`), or no vector at all if not `embedded`, nor for a chunk
    `unembedded` numbers; a chunk holding `hidden` is marked hidden."""
    parsed = parse_prefix_label(settings.content_provider_model())
    assert parsed is not None
    lines: list[tuple[str, dict[str, object]]] = [
        (line, {"char_start": start}) for start, line in _chunks(text)
    ]
    rows = []
    for i, (chunk, meta) in enumerate([(c.text, c.meta) for c in cut] or lines):
        marked = hidden and hidden in chunk
        rows.append(
            {
                "org": org,
                "namespace": ns,
                "source_uri": uri,
                "chunk_idx": i,
                "content": chunk,
                "chunk_metadata": json.dumps({**meta, "revision": revision}),
                "embedding_model": model or parsed[1],
                "embedding_dim": settings.embedding_dim,
                "embedding": _vector(version % 1000 + i),
                "doc_version": version,
                "ingested_at": _now(),
                "created_at": _now(),
                "agent": "importer",
                "user_id": "ana",
                "session_id": "-",
                "hidden": int(bool(marked)),
                "hidden_reason": "secret" if marked else "",
                "hidden_passage": passage_sha256(hidden) if marked else "",
                **(who or {}),
            }
        )
    cell = ch.get_client()
    vectored = [r for r in rows if embedded and r["chunk_idx"] not in unembedded]
    if vectored:
        await cell.insert("chunk_ivf", copy_rows(vectored))
    kept = {r["chunk_idx"] for r in vectored} if is_mirror_name(ns) else set()
    rows = [r if r["chunk_idx"] in kept else {**r, "embedding": []} for r in rows]
    await cell.insert("chunks", rows)


async def _main_head(
    org: str,
    uri: str,
    version: int,
    text: str,
    *,
    revision: int,
    chunks: int | None,
    deleted: bool = False,
    ns: str = NS,
    **row: Any,
) -> None:
    """`uri`'s head at `version` holding `text`, serving the chunks of version `chunks`
    (None: its commit recorded none), with main's content hash of its title and text, of
    its row's writer (ana unless `row` names another `user_id`)."""
    title = row.pop("title", f"title of {uri}")
    doc = {
        "org": org,
        "namespace": ns,
        "source_uri": uri,
        "version": version,
        "revision": revision,
        "title": title,
        "tags": row.pop("tags", ["kb"]),
        "user_id": "ana",
        "agent": "importer",
        "session_id": "-",
        "reach_removed": [],
        "content_sha256": sha256_document_text(f"{title}\n{text}"),
        "metadata": "{}",
        "doc_id": str(uuid.uuid4()),
        "ingested_at": _now(),
        # The empty values a write's head row holds of the columns a shard keeps plain.
        "actor": "",
        "source_class": "",
        "hidden_checked": 0,
        "hidden_visible_by": "",
        **row,
    }
    if deleted:
        doc["superseded_at"] = _now()
    await pg.execute(
        "INSERT INTO loom.knowledge_heads (org, namespace, source_uri, version, revision, "
        "deleted, user_id, row, chunks_revision, chunks_version) "
        "VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10)",
        org,
        ns,
        uri,
        version,
        revision,
        deleted,
        doc["user_id"],
        pg_documents.encode_row(doc),
        None if chunks is None else revision,
        chunks,
    )


async def _source(org: str, ns: str, name: str, source_id: uuid.UUID, **columns: Any) -> None:
    names = ["org", "namespace", "name", "source_id", "version", "org_cursor", *columns]
    values = [org, ns, name, source_id, 1, "", *columns.values()]
    marks = ", ".join(f"${i}" for i in range(1, len(values) + 1))
    await pg.execute(
        f"INSERT INTO loom.knowledge_sources ({', '.join(names)}) VALUES ({marks})", *values
    )


class Fixture:
    """What `_populate` wrote: the head version of each address, and the mirror's name."""

    def __init__(self, v: int, mirror: str) -> None:
        self.v = v
        self.mirror = mirror
        self.copy = mirror_uri("gdrive://file/1", str(DRIVE))


async def _populate(org: str) -> Fixture:
    """Main's documents of `org`: in `NS` an edited document (two versions, the first by
    another writer and class), one deleted by a tombstone over its chunks, one whose
    metadata edit kept its chunks and set its description and change note, one with a
    hidden passage, one of an inactive source, the wiki source's sync state and a sync head
    an earlier source of a name left; in the namespace's mirror a mirrored source's copy
    with its list."""
    v = time.time_ns()
    mirror = new_mirror_name()
    await _source(org, NS, "wiki", WIKI)
    await _source(org, NS, "crawl", CRAWL, active=False)
    await _source(org, NS, "drive", DRIVE, access="mirrored", credential_mode="worker")
    await pg.execute(
        "INSERT INTO loom.knowledge_mirrors (org, namespace, mirror) VALUES ($1, $2, $3)",
        org,
        NS,
        mirror,
    )
    first = "first draft\nof the plan\n"
    drafter = {"agent": "drafter", "user_id": "bo", "source_class": "external"}
    await _main_version(org, "doc://edited", v, first, revision=1, **drafter)
    final = "final plan\nshipped today\n"
    await _main_version(org, "doc://edited", v + 10, final, revision=2)
    await _main_head(org, "doc://edited", v + 10, final, revision=2, chunks=v + 10)

    removed = "removed notes\nin full\n"
    await _main_version(org, "doc://gone", v + 20, removed, revision=1)
    # The tombstone's row holds the text it deleted; it commits no chunks.
    await _document(org, NS, "doc://gone", v + 25, removed, revision=1, superseded_at=_now())
    await _main_head(org, "doc://gone", v + 25, removed, revision=1, chunks=v + 20, deleted=True)

    kept = "kept text\nunder a new title\n"
    await _main_version(org, "doc://renamed", v + 40, kept, revision=1)
    noted = {"description": "what this doc is", "change_note": "renamed"}
    await _document(org, NS, "doc://renamed", v + 45, kept, revision=1, **noted)
    await _main_head(org, "doc://renamed", v + 45, kept, revision=1, chunks=v + 40, title="New")

    secret = f"public intro\n{HIDDEN}\nmore text\n"
    await _main_version(org, "doc://hidden", v + 30, secret, revision=1, hidden=HIDDEN)
    tags = [source_tag("wiki")]
    await _main_head(org, "doc://hidden", v + 30, secret, revision=1, chunks=v + 30, tags=tags)

    await _main_version(org, "doc://crawled", v + 50, "crawled page\n", revision=1)
    crawled = [source_tag("crawl")]
    await _main_head(
        org, "doc://crawled", v + 50, "crawled page\n", revision=1, chunks=v + 50, tags=crawled
    )

    copy = mirror_uri("gdrive://file/1", str(DRIVE))
    shared = "shared plan\nfor the team\n"
    await _main_version(org, copy, v + 60, shared, revision=1, ns=mirror)
    await _main_head(
        org,
        copy,
        v + 60,
        shared,
        revision=1,
        chunks=v + 60,
        ns=mirror,
        tags=[source_id_tag(str(DRIVE))],
        access_json=ACCESS,
    )
    members = {"items": {"page-1": "doc://hidden", "page-2": "doc://other"}}
    row = pg_cursors.Row(source_id=str(WIKI), value="cursor-7", members=members)
    await pg_cursors.put(org, SYNC_STATE_CONSUMER, NS, "wiki", row)
    # A head an earlier source of the name left: its id is the name, which keys no entry.
    left = pg_cursors.Row(source_id="old", value="c", members={"items": {"p": "doc://x"}})
    await pg_cursors.put(org, SYNC_STATE_CONSUMER, NS, "old", left)
    return Fixture(v, mirror)


async def _entry(org: str, ns: str = NS) -> Entry:
    return (await content_directory.resolve(org, [ns])).placed[ns]


async def _shard_rows(entry: Entry, sql: str, **params: Any) -> list[dict[str, Any]]:
    c = await content_directory.writer_client(entry.shard_of_bucket(0))
    return await c.query_all(sql, {"org_id": entry.org_id, "ns_id": entry.ns_id, **params})


async def _versions(entry: Entry, table: str) -> dict[tuple[bytes, int], int]:
    rows = await _shard_rows(
        entry,
        f"SELECT doc_key, content_version, count() AS n FROM {table} "
        "WHERE org_id = {org_id:UInt64} AND ns_id = {ns_id:UInt64} "
        "GROUP BY doc_key, content_version",
    )
    return {(bytes(r["doc_key"]), int(r["content_version"])): int(r["n"]) for r in rows}


async def _posted(entry: Entry, table: str = "postings") -> set[tuple[int, int]]:
    """The `(doc_key8, content_version)` pairs the shard holds rows of `table` of, `postings`
    or `pair_postings`."""
    rows = await _shard_rows(
        entry,
        f"SELECT DISTINCT doc_key8, content_version FROM {table} "
        "WHERE org_id = {org_id:UInt64} AND ns_id = {ns_id:UInt64}",
    )
    return {(int(r["doc_key8"]), int(r["content_version"])) for r in rows}


async def _heads(entry: Entry) -> list[dict[str, Any]]:
    return await _shard_rows(
        entry,
        "SELECT doc_key, content_version, head_version, toString(state) AS state, source_id, "
        "access_group, key_no, hex(wrapped_key) AS wrapped, enc FROM heads "
        "WHERE org_id = {org_id:UInt64} AND ns_id = {ns_id:UInt64}",
    )


async def _sealed(entry: Entry, head: dict[str, Any]) -> Any:
    """What `head`'s `enc` holds, opened under its document key."""
    ref = (entry.namespace, head["source_id"], int(head["key_no"]))
    async with pg.connection() as conn:
        key = (await source_keys.read_keys(conn, entry.org, [ref]))[ref]
    wrap, _ = content_seal.subkeys(key)
    document = content_seal.unwrap(wrap, bytes.fromhex(head["wrapped"]))
    at = content_seal.place(
        "heads", "enc", entry.org_id, entry.ns_id, bytes(head["doc_key"]), head["content_version"]
    )
    return content_seal.unseal(head["enc"], document, at)


async def test_an_org_copies_every_version_and_verifies(
    shards: Shards, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Pages of two documents and of one sync member, so the copy pages both.
    monkeypatch.setattr(settings, "content_cutover_page_documents", 2)
    monkeypatch.setattr(settings, "content_cutover_page_members", 1)
    org = unique_org("cutover")
    f = await _populate(org)
    v = f.v
    before_members = await pg_cursors.members(SYNC_STATE_CONSUMER, org, NS, "wiki")

    assert await content_cutover.cutover_org(org) == sorted([NS, f.mirror])
    assert await store.done(org, NS) and await store.done(org, f.mirror)
    entry = await _entry(org)
    assert entry.models == (settings.content_provider_model(),)

    heads = await _heads(entry)
    states = {(bytes(h["doc_key"]), int(h["content_version"])): h["state"] for h in heads}
    # The tombstone and the metadata edit keep their own versions, holding the chunks they
    # kept; those versions are no heads of their own.
    assert states == {
        (doc_address("doc://edited"), v): "superseded",
        (doc_address("doc://edited"), v + 10): "live",
        (doc_address("doc://gone"), v + 25): "deleted",
        (doc_address("doc://renamed"), v + 45): "live",
        (doc_address("doc://hidden"), v + 30): "live",
        (doc_address("doc://crawled"), v + 50): "live",
    }
    assert {int(h["head_version"]) for h in heads} == {0}
    source = {bytes(h["doc_key"]): h["source_id"] for h in heads}
    assert source[doc_address("doc://hidden")] == WIKI
    assert source[doc_address("doc://crawled")] == CRAWL
    assert source[doc_address("doc://edited")] == DIRECT
    # Live and deleted heads keep their vectors, read from `loom.chunk_ivf`; only live ones
    # are coded, and nothing is queued to be embedded again.
    vectors = await _versions(entry, "vectors")
    assert set(vectors) == {k for k, s in states.items() if s in ("live", "deleted")}
    assert vectors[(doc_address("doc://gone"), v + 25)] == 2
    codes = await _versions(entry, "vector_codes")
    assert set(codes) == {k for k, s in states.items() if s == "live"}
    assert codes == {k: vectors[k] for k in codes}
    assert await _versions(entry, "embed_queue") == {}
    assert (doc_address("doc://gone"), v + 25) in await _versions(entry, "segments")

    caller = principals()
    got = await shard_reads.get(org, NS, "doc://edited", caller)
    assert got.document is not None
    assert (got.document.text, got.document.revision) == ("final plan\nshipped today\n", 2)
    first = await shard_reads.get(org, NS, "doc://edited", caller, revision=1)
    assert first.document is not None and first.document.text == "first draft\nof the plan\n"
    # An earlier revision answers with the head's title and tags, as main's history read
    # does, and the hash of that title and its text.
    title = "title of doc://edited"
    assert (first.document.title, first.document.tags) == (title, ("kb",))
    assert first.document.content_sha256 == sha256_document_text(
        f"{title}\nfirst draft\nof the plan\n"
    )
    # It is the writer and class its chunks name, not the head's.
    assert (first.document.agent, first.document.user_id) == ("drafter", "bo")
    assert first.document.source_class == "external"
    assert (got.document.agent, got.document.user_id) == ("importer", "ana")
    assert got.document.source_class == "imported"
    renamed = await shard_reads.get(org, NS, "doc://renamed", caller)
    assert renamed.document is not None
    assert renamed.document.text == "kept text\nunder a new title\n"
    [noted] = [h for h in heads if bytes(h["doc_key"]) == doc_address("doc://renamed")]
    sealed = await _sealed(entry, noted)
    assert (sealed["description"], sealed["change_note"]) == ("what this doc is", "renamed")
    # The earlier version keeps the head's sealed metadata, less its change note.
    edited = [h for h in heads if bytes(h["doc_key"]) == doc_address("doc://edited")]
    earlier, newest = sorted(edited, key=lambda h: int(h["content_version"]))
    kept = await _sealed(entry, newest)
    kept.pop("change_note")
    assert await _sealed(entry, earlier) == kept

    # The hidden chunk keeps its mark on its vector.
    hidden = await _shard_rows(
        entry,
        "SELECT chunk, hidden FROM vectors WHERE org_id = {org_id:UInt64} "
        f"AND ns_id = {{ns_id:UInt64}} AND doc_key = unhex('{doc_address('doc://hidden').hex()}') "
        "ORDER BY chunk",
    )
    assert [(int(r["chunk"]), int(r["hidden"])) for r in hidden] == [(0, 0), (1, 1), (2, 0)]
    assert await shard_sync.members(SYNC_STATE_CONSUMER, org, NS, "wiki") == before_members

    # The mirrored copy is its source's, in its list's group, and admits only its reader.
    mirror = await _entry(org, f.mirror)
    [copied] = await _heads(mirror)
    assert copied["source_id"] == DRIVE and copied["state"] == "live"
    group = list_group(mirror.ns_id, DRIVE, from_json(ACCESS), classified=True)
    assert bytes(copied["access_group"]) == group.id
    assert (await shard_reads.get(org, f.mirror, f.copy, caller)).document is None
    assert set(await _versions(mirror, "vector_codes")) == {(doc_address(f.copy), v + 60)}

    # Verified once, it is not copied again.
    assert await content_cutover.cutover_org(org) == []


async def test_a_namespace_of_deleted_documents_alone_verifies(shards: Shards) -> None:
    """Fails when a namespace whose vectors are all deleted versions' expects code rows."""
    org = unique_org("cutover-trash")
    v = time.time_ns()
    await _main_version(org, "doc://trashed", v, "old notes\n", revision=1)
    await _document(
        org, NS, "doc://trashed", v + 5, "old notes\n", revision=1, superseded_at=_now()
    )
    await _main_head(org, "doc://trashed", v + 5, "old notes\n", revision=1, chunks=v, deleted=True)
    assert await content_cutover.cutover_namespace(org, NS)
    entry = await _entry(org)
    assert set(await _versions(entry, "vectors")) == {(doc_address("doc://trashed"), v + 5)}
    assert await _versions(entry, "vector_codes") == {}


async def test_a_live_heads_chunk_main_never_embedded_is_queued_alone(shards: Shards) -> None:
    """Fails when a live head's chunk that main never embedded gets no queue row, so it is
    never embedded, or when its chunk that main embedded is queued as well."""
    org = unique_org("cutover-queue")
    v = time.time_ns()
    text = "embedded line\nnever embedded\n"
    await _document(org, NS, "doc://half", v, text, revision=1)
    await _main_chunks(org, "doc://half", v, text, revision=1, unembedded={1})
    await _main_head(org, "doc://half", v, text, revision=1, chunks=v)
    assert await content_cutover.cutover_namespace(org, NS)
    entry = await _entry(org)
    queued = await _shard_rows(
        entry,
        "SELECT doc_key, content_version, chunk, model FROM embed_queue "
        "WHERE org_id = {org_id:UInt64} AND ns_id = {ns_id:UInt64}",
    )
    held = (doc_address("doc://half"), v)
    assert [
        (bytes(r["doc_key"]), int(r["content_version"]), int(r["chunk"]), r["model"])
        for r in queued
    ] == [(*held, 1, entry.models[0])]
    assert await _versions(entry, "vectors") == {held: 1}
    assert await _versions(entry, "vector_codes") == {held: 1}


async def test_a_purged_tombstone_and_an_unhashed_head_verify_with_mains_hash(
    shards: Shards,
) -> None:
    """Fails when the copy hashes a head whose hash it cannot check from its segments: a
    tombstone whose versions the retired purge deleted, its head and its text kept, and a
    head stored without a hash, beside a live document."""
    org = unique_org("cutover-hash")
    v = time.time_ns()
    await _main_version(org, "doc://live", v, "live notes\n", revision=1)
    await _main_head(org, "doc://live", v, "live notes\n", revision=1, chunks=v)
    purged = "purged notes\n"
    await _document(org, NS, "doc://purged", v + 15, purged, revision=1, superseded_at=_now())
    await _main_head(org, "doc://purged", v + 15, purged, revision=1, chunks=v + 10, deleted=True)
    await _main_version(org, "doc://unhashed", v + 20, "older row\n", revision=1)
    await _main_head(
        org, "doc://unhashed", v + 20, "older row\n", revision=1, chunks=v + 20, content_sha256=""
    )
    assert await content_cutover.cutover_namespace(org, NS)
    entry = await _entry(org)
    states = {bytes(h["doc_key"]): h["state"] for h in await _heads(entry)}
    assert states[doc_address("doc://purged")] == "deleted"
    assert (doc_address("doc://purged"), v + 15) not in await _versions(entry, "segments")
    held = {"doc://live": 0, "doc://purged": 0, "doc://unhashed": 0}
    twin = await pg_documents.head_hashes(org, NS, held)
    assert await shard_heads.head_hashes(org, NS, held) == twin


@pytest.mark.parametrize("chunked", ["none", "other model", "other text"])
async def test_live_heads_whose_chunks_do_not_hold_their_text_are_named_in_one_refusal(
    shards: Shards, monkeypatch: pytest.MonkeyPatch, chunked: str
) -> None:
    """Fails when a live head main keeps the text of is copied without it, when a row built
    for such a head lands, or when the first such head ends the copy: heads with no chunks,
    with chunks under another model only (an embedder changed since), or with chunks of
    other text, for which the copy builds postings and vectors or, for chunks main never
    embedded, queue rows, on pages either side of a document it copies, the first with an
    earlier version, which is left out with its head. The rest is copied, and one refusal
    after the last page counts them all and names the first."""
    monkeypatch.setattr(settings, "content_cutover_page_documents", 1)
    monkeypatch.setattr(content_cutover, "_NAMED", 1)
    org = unique_org("cutover-unchunked")
    v = time.time_ns()
    text = "main keeps\nthis text\n"
    await _main_version(org, "doc://b-kept", v, text, revision=1)
    await _main_head(org, "doc://b-kept", v, text, revision=1, chunks=v)
    # doc://a-refused's head is its second revision, after an earlier draft.
    await _main_version(org, "doc://a-refused", v - 10, "an earlier draft\n", revision=1)
    # In the "other text" case doc://c-refused's chunks carry no vector, so the copy would
    # queue them.
    for uri, revision, embedded in (("doc://a-refused", 2, True), ("doc://c-refused", 1, False)):
        await _document(org, NS, uri, v, text, revision=revision)
        if chunked == "other model":
            await _main_chunks(org, uri, v, text, revision=revision, model="other-model")
        elif chunked == "other text":
            await _main_chunks(
                org, uri, v, "chunked once\nlong ago\n", revision=revision, embedded=embedded
            )
        await _main_head(org, uri, v, text, revision=revision, chunks=v)
    refusal = (
        "heads whose chunks under the served model do not hold their text, "
        r"2 in all: 'doc://a-refused', \.\.\.$"
    )
    with pytest.raises(content_cutover.CutoverMismatch, match=refusal):
        await content_cutover.cutover_namespace(org, NS)
    assert not await store.done(org, NS)
    entry = await _entry(org)
    copied = {(doc_address("doc://b-kept"), v)}
    for table in ("heads", "segments", "vectors", "chunk_terms"):
        assert set(await _versions(entry, table)) == copied, table
    for table in ("postings", "pair_postings"):
        assert await _posted(entry, table) == {(doc_key8(k), cv) for k, cv in copied}, table
    assert await _versions(entry, "embed_queue") == {}
    assert await _versions(entry, "vector_codes") == {}


async def test_refused_heads_past_the_bound_on_listed_names_are_counted(shards: Shards) -> None:
    """Fails when a refusal lists an address past what is left of the bound on listed
    names, or ends its list with no sign that more were left out: two live heads with no
    chunks, whose quoted addresses fit the bound alone but not together."""
    org = unique_org("cutover-long")
    v = time.time_ns()
    first, second = (f"doc://{c}-" + "x" * (LISTED_BYTES // 2) for c in "ab")
    for uri in (first, second):
        await _document(org, NS, uri, v, "text\n", revision=1)
        await _main_head(org, uri, v, "text\n", revision=1, chunks=v)
    with pytest.raises(content_cutover.CutoverMismatch) as refused:
        await content_cutover.cutover_namespace(org, NS)
    entry = await _entry(org)
    assert str(refused.value) == (
        f"{entry.quoted()}: heads whose chunks under the served model do not hold their "
        f"text, 2 in all: {quoted_name(first)}, ..."
    )
    assert await _versions(entry, "heads") == {}


async def test_a_stopped_copy_copies_again_from_the_start(
    shards: Shards, monkeypatch: pytest.MonkeyPatch
) -> None:
    org = unique_org("cutover-stop")
    await _populate(org)

    async def stop(*_: Any) -> None:
        raise RuntimeError("stopped")

    monkeypatch.setattr(content_cutover, "verify", stop)
    with pytest.raises(RuntimeError, match="stopped"):
        await content_cutover.cutover_namespace(org, NS)
    assert not await store.done(org, NS)
    monkeypatch.undo()

    assert await content_cutover.cutover_namespace(org, NS)
    entry = await _entry(org)
    assert set((await _versions(entry, "heads")).values()) == {1}
    assert set((await _versions(entry, "segments")).values()) <= {1, 2, 3}


async def test_a_namespace_refused_under_one_served_model_copies_under_the_next(
    shards: Shards, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a namespace refused under one served model keeps that model in its
    directory row, so a run after the served embedder changed reads main under the old
    model and refuses again. Main keeps doc://both's chunks under the served model and
    another, and doc://served's under the served model alone: a run under the other model
    copies doc://both and refuses doc://served; the next run, under the served model,
    copies both, and no vector of the other model stays on the shard."""
    org = unique_org("cutover-model")
    v = time.time_ns()
    texts = {uri: f"text of {uri}\nkept by main\n" for uri in ("doc://both", "doc://served")}
    for uri, text in texts.items():
        await _main_version(org, uri, v, text, revision=1)
        await _main_head(org, uri, v, text, revision=1, chunks=v)
    both = texts["doc://both"]
    await _main_chunks(org, "doc://both", v, both, revision=1, model="other-model")
    served = settings.content_provider_model()
    parsed = parse_prefix_label(served)
    assert parsed is not None
    other = f"prefix:{parsed[0]}:other-model"

    with monkeypatch.context() as m:
        m.setattr(type(settings), "content_provider_model", lambda _self: other)
        refusal = "do not hold their text, 1 in all: 'doc://served'$"
        with pytest.raises(content_cutover.CutoverMismatch, match=refusal):
            await content_cutover.cutover_namespace(org, NS)
    assert not await store.done(org, NS)
    [entry] = await content_directory.org_entries(org, [NS])
    assert entry.models == (other,)
    model_sql = (
        "SELECT DISTINCT model FROM vectors "
        "WHERE org_id = {org_id:UInt64} AND ns_id = {ns_id:UInt64}"
    )
    assert [r["model"] for r in await _shard_rows(entry, model_sql)] == [other]

    assert await content_cutover.cutover_namespace(org, NS)
    assert await store.done(org, NS)
    [entry] = await content_directory.org_entries(org, [NS])
    assert (entry.models, entry.retired) == ((served,), ())
    assert [r["model"] for r in await _shard_rows(entry, model_sql)] == [served]
    assert set(await _versions(entry, "heads")) == {
        (doc_address("doc://both"), v),
        (doc_address("doc://served"), v),
    }


@pytest.mark.parametrize("left_out", ["vectors", "segments"])
async def test_a_copy_that_builds_fewer_rows_than_main_holds_does_not_verify(
    shards: Shards, monkeypatch: pytest.MonkeyPatch, left_out: str
) -> None:
    """Fails when the verify compares the shard with what the copy built, not with main."""
    org = unique_org("cutover-short")
    await _populate(org)
    tables = tuple(t for t in content_cutover._TABLES if t != left_out)
    monkeypatch.setattr(content_cutover, "_TABLES", tables)
    with pytest.raises(content_cutover.CutoverMismatch, match=left_out):
        await content_cutover.cutover_namespace(org, NS)
    assert not await store.done(org, NS)


async def test_a_copy_that_drops_a_sync_member_does_not_verify(
    shards: Shards, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the sync entries expected are the rows the copy built."""
    org = unique_org("cutover-sync")
    await _populate(org)
    rows = shard_sync.entry_rows
    monkeypatch.setattr(shard_sync, "entry_rows", lambda *a: rows(*a)[1:])
    with pytest.raises(content_cutover.CutoverMismatch, match="sync_entries"):
        await content_cutover.cutover_namespace(org, NS)
    assert not await store.done(org, NS)


async def test_a_shard_holding_other_rows_does_not_verify(shards: Shards) -> None:
    org = unique_org("cutover-check")
    await _populate(org)
    await content_cutover.cutover_namespace(org, NS)
    entry = await _entry(org)
    c = await content_directory.writer_client(entry.shard_of_bucket(0))
    expected = content_cutover.Expected()
    found = await store.counts(c, entry.org_id, entry.ns_id)
    expected.heads.update(found["heads"])
    expected.checksum = found["checksum"]
    expected.documents = found["documents"]
    expected.segments = found["segments"] + 1
    expected.vectors.update(found["vectors"])
    expected.coded.update(found["vector_codes"])
    expected.sync_entries = found["sync_entries"]
    with pytest.raises(content_cutover.CutoverMismatch, match="segments"):
        await content_cutover.verify(c, entry, expected)
    expected.segments -= 1
    await content_cutover.verify(c, entry, expected)


async def test_the_shard_heads_answer_as_their_postgres_twins(shards: Shards) -> None:
    """The twin-shape table: one fixture written to main's tables and copied to the shard,
    each `shard_heads` function's answer against its `pg_documents` twin's, the mirrored
    copy's permission list among them."""
    org = unique_org("cutover-twins")
    f = await _populate(org)
    assert await content_cutover.cutover_org(org) == sorted([NS, f.mirror])
    uris = ["doc://crawled", "doc://edited", "doc://gone", "doc://hidden", "doc://renamed"]
    uris.append("doc://never")
    held = {u: 0 for u in uris} | {"doc://edited": f.v + 10, "doc://renamed": f.v + 45}
    # `source_link` is a column main materializes, which its head rows never hold.
    plain = ("title", "tags", "user_id", "agent", "session_id", "revision", "reach_removed")
    pairs = [(NS, u) for u in uris] + [(f.mirror, f.copy)]
    cases: list[tuple[str, Any, Any]] = [
        (
            "heads by columns",
            lambda m: m.heads(org, NS, uris, columns=(*plain, "content_sha256", "version")),
            None,
        ),
        ("heads by version", lambda m: m.heads(org, NS, uris, columns=("version",)), None),
        ("head_lists", lambda m: m.head_lists(org, NS, uris), None),
        ("a mirrored copy's head_lists", lambda m: m.head_lists(org, f.mirror, [f.copy]), None),
        ("head_lists_with_metadata", lambda m: m.head_lists_with_metadata(org, NS, uris), None),
        # A shard keeps no plain measure of a version's text.
        (
            "head_revisions",
            lambda m: m.head_revisions(org, NS, held),
            lambda found: {u: r._replace(text_bytes=0) for u, r in found.items()},
        ),
        ("head_hashes", lambda m: m.head_hashes(org, NS, held), None),
        # A shard's head serves its own version's segments: a metadata edit's and a
        # tombstone's chunks are copied under its version, where main serves the chunks of
        # the commit that inserted them.
        (
            "serving",
            lambda m: m.serving(org, pairs),
            lambda found: {k: s._replace(chunks_version=_version(f, k)) for k, s in found.items()},
        ),
    ]
    for name, call, shaped in cases:
        twin = await call(pg_documents)
        if shaped is not None:
            twin = shaped(twin)
        assert await call(shard_heads) == twin, name
    assert (await shard_heads.head_lists(org, f.mirror, [f.copy]))[f.copy] != ""
    # The learnings' check of which documents have a live head, as main's heads mark them.
    found = await pg_documents.head_revisions(org, NS, held)
    live = {u for u, head in found.items() if not head.deleted}
    assert await shard_reads.live(org, NS, uris) == live
    assert live == {"doc://crawled", "doc://edited", "doc://hidden", "doc://renamed"}


def _version(f: Fixture, key: tuple[str, str]) -> int:
    """The version a fixture's head serves its chunks at on a shard: its own."""
    versions = {"doc://edited": 10, "doc://gone": 25, "doc://renamed": 45, "doc://hidden": 30}
    return f.v + versions.get(key[1], 50 if key[0] == NS else 60)


async def test_the_shard_text_answers_as_its_postgres_twin(shards: Shards) -> None:
    """`shard_segments.text_at` reads every text column of each head's version from its
    segments and its head as `document_text.text_at` reads it from main: the text and its
    preview, the description and change note, and the hidden passages, checked, shown and
    reviewed."""
    org = unique_org("cutover-text")
    f = await _populate(org)
    shown = f"shown intro\n{HIDDEN}\n"
    start = shown.index(HIDDEN)
    span = HiddenSpan(HIDDEN_SHA, "secret", "", start, start + len(HIDDEN))
    await _main_chunks(org, "doc://shown", f.v + 70, shown, revision=1, hidden=HIDDEN)
    await _document(
        org,
        NS,
        "doc://shown",
        f.v + 70,
        shown,
        revision=1,
        hidden_json=spans_json([span], checked=True),
        hidden_visible=[HIDDEN_SHA],
        hidden_reviewed=[HIDDEN_SHA],
    )
    await _main_head(
        org, "doc://shown", f.v + 70, shown, revision=1, chunks=f.v + 70, hidden_checked=True
    )
    assert await content_cutover.cutover_org(org) == sorted([NS, f.mirror])
    at = {
        "doc://edited": (f.v + 10, False),
        "doc://gone": (f.v + 25, False),
        "doc://renamed": (f.v + 45, False),
        "doc://hidden": (f.v + 30, False),
        "doc://shown": (f.v + 70, False),
        "doc://never": (f.v, False),
    }
    main = await document_text.text_at(org, NS, at)
    found = await shard_segments.text_at(org, NS, at)
    assert found == main and found.keys() == at.keys() - {"doc://never"}
    assert found["doc://renamed"]["change_note"] == "renamed"
    assert found["doc://shown"]["hidden_visible"] == [HIDDEN_SHA]
    assert found["doc://shown"]["hidden_reviewed"] == [HIDDEN_SHA]
    for columns in (("content_preview",), ("description", "change_note"), ("hidden_json",)):
        assert await shard_segments.text_at(org, NS, at, columns=columns) == {
            u: {c: row[c] for c in columns} for u, row in main.items()
        }, columns


async def test_the_source_document_reads_answer_as_their_postgres_twins(shards: Shards) -> None:
    """`shard_documents` answers as the Postgres reads of `source_documents` for the same
    documents: the title projection, the list projection, the text read, the ordinary
    families and the mirrored copies' listing."""
    org = unique_org("cutover-sources")
    f = await _populate(org)
    assert await content_cutover.cutover_org(org) == sorted([NS, f.mirror])
    for uri, version, revision in (
        ("doc://edited", f.v + 10, 2),
        ("doc://renamed", f.v + 45, 1),
        ("doc://hidden", f.v + 30, 1),
        ("doc://edited", f.v, 1),  # not the head's version
        ("doc://gone", f.v + 25, 1),  # deleted
    ):
        for name in ("title_projection", "list_projection", "contents"):
            main = await getattr(source_documents, name)(org, NS, uri, version, revision)
            found = await getattr(shard_documents, name)(org, NS, uri, version, revision)
            assert found == main, (name, uri, version)
    pairs = [(NS, "doc://edited"), (NS, "doc://gone"), (NS, "doc://never")]
    for superseded in (False, True):
        main_families = await source_documents.ordinary_families(
            org, pairs, include_superseded=superseded
        )
        assert main_families == await shard_documents.ordinary_families(
            org, pairs, include_superseded=superseded
        )
    sources = {(f.mirror, str(DRIVE)): NS}
    async with source_documents.list_candidates(org, sources, None) as rows:
        main_rows = [row async for row in rows]
    async with shard_documents.list_candidates(org, sources) as rows:
        assert [row async for row in rows] == main_rows
    assert main_rows and main_rows[0]["public_uri"] == "gdrive://file/1"


# A Markdown document whose top headings are `##`, with two sibling sections of one title.
OUTLINED = (
    "## Setup\n\nInstall the package and set the token first.\n\n"
    "## Usage\n\nCall the client with the token and read the answer.\n\n"
    "## Setup\n\nA second setup section under the same title.\n"
)
OUTLINED_HIDDEN = "Call the client with the token and read the answer."


async def _outlined(org: str, uri: str, version: int) -> None:
    """`OUTLINED` at `version` of `uri` as main's write keeps it: its row, its chunks as the
    chunker cut them, each with its heading path, level and index, the one holding
    `OUTLINED_HIDDEN` hidden, and its head."""
    chunks = chunk_document(OUTLINED, spec=window_spec(200, 0.82))
    start = OUTLINED.index(OUTLINED_HIDDEN)
    span = HiddenSpan(
        passage_sha256(OUTLINED_HIDDEN), "secret", "", start, start + len(OUTLINED_HIDDEN)
    )
    hidden_json = spans_json([span], checked=False)
    row = {"hidden_json": hidden_json, "revision": 1, "title": f"title of {uri}"}
    await _document(org, NS, uri, version, OUTLINED, **row)
    await _main_chunks(org, uri, version, OUTLINED, revision=1, hidden=OUTLINED_HIDDEN, cut=chunks)
    await _main_head(org, uri, version, OUTLINED, revision=1, chunks=version)


@contextlib.contextmanager
def _person(org: str) -> Iterator[None]:
    """In-process calls in this block act as a person's writer token on `NS`."""
    before = current_auth()
    set_current_auth(
        AuthInfo(
            subject="it@example.com",
            org=org,
            namespaces=(NS,),
            roles=(Role.WRITER,),
            is_service_account=False,
        )
    )
    try:
        yield
    finally:
        set_current_auth(before)


def _outline_answer(out: KnowledgeOutlineOutput) -> dict[str, Any]:
    """What an outline answers of the document's chunks."""
    return out.model_dump(
        include={
            "found",
            "title",
            "source_class",
            "structured",
            "chunk_count",
            "sections",
            "section_content",
            "section_chunk_idxs",
            "hidden_omitted",
        }
    )


async def test_the_outline_answers_as_mains_outline(shards: Shards) -> None:
    """The shard's outline, built into main's answer as `knowledge.outline` builds it
    (`document_reads._outline_output`), answers as main's `knowledge.outline` for the same
    documents: each section at its heading's level, sibling headings of one title apart,
    a hidden chunk left out and counted, a section's text, and a document with no
    headings, a deleted one or one never written."""
    org = unique_org("cutover-outline")
    f = await _populate(org)
    await _outlined(org, "doc://outlined", f.v + 80)
    assert await content_cutover.cutover_org(org) == sorted([NS, f.mirror])
    caller = principals()
    uris = ("doc://outlined", "doc://hidden", "doc://edited", "doc://gone", "doc://never")
    with _person(org):
        for uri, section in itertools.product(uris, ([], ["Setup"])):
            asked = KnowledgeOutlineInput(
                org=org, namespace=NS, source_uri=uri, section_path=section
            )
            main = _outline_answer(await document_reads.handle_knowledge_outline(asked))
            read = await shard_reads.outline(org, NS, uri, caller)
            if read.outline is None:
                assert not main["found"], uri
                continue
            o = read.outline
            built = document_reads._outline_output(
                asked, o.title, o.source_class, o.chunks, o.labels
            )
            built.hidden_omitted = o.hidden_omitted
            assert _outline_answer(built) == main, (uri, section)
    found = await shard_reads.outline(org, NS, "doc://outlined", caller)
    assert found.outline is not None and found.outline.hidden_omitted == 1
    built = document_reads._outline_output(
        KnowledgeOutlineInput(org=org, namespace=NS, source_uri="doc://outlined"),
        found.outline.title,
        found.outline.source_class,
        found.outline.chunks,
        found.outline.labels,
    )
    assert [(e.path, e.depth) for e in built.sections] == [(["Setup"], 2), (["Setup"], 2)]


async def test_the_learnings_check_answers_as_mains(shards: Shards) -> None:
    """Whether a bot's rule is served answers on the shards as main answers it for the same
    documents: a rule whose `learning://` document is live, one whose document was deleted,
    and a bot with no rule under the key."""
    org = unique_org("cutover-rules")
    f = await _populate(org)
    live, deleted = uuid.uuid4(), uuid.uuid4()
    for cid, key in ((live, "rule/escalate"), (deleted, "rule/refund")):
        await pg.execute(
            "INSERT INTO loom.learning_candidates (org, namespace, candidate_id, agent, "
            "memory_key, memory_type, proposed_value, status, proposed_at, version, "
            "source_kind) VALUES ($1, $2, $3, 'support-bot', $4, 'semantic', '\"a rule\"', "
            "'promoted', now(), 2, $5)",
            org,
            NS,
            cid,
            key,
            ASSISTANT_RULE_KIND,
        )
    rule = "a rule\n"
    await _main_version(org, f"learning://{live}", f.v + 90, rule, revision=1)
    await _main_head(org, f"learning://{live}", f.v + 90, rule, revision=1, chunks=f.v + 90)
    gone = f"learning://{deleted}"
    await _main_version(org, gone, f.v + 91, rule, revision=1)
    await _document(org, NS, gone, f.v + 92, rule, revision=1, superseded_at=_now())
    await _main_head(org, gone, f.v + 92, rule, revision=1, chunks=f.v + 91, deleted=True)
    asked = [
        ("support-bot", "rule/escalate"),
        ("support-bot", "rule/refund"),
        ("other-bot", "rule/escalate"),
    ]
    main = [await learnings.rule_promoted(org, NS, agent, key) for agent, key in asked]
    assert main == [True, False, False]
    assert await content_cutover.cutover_org(org) == sorted([NS, f.mirror])
    found = [
        await assistant_learnings.shard_rule_promoted(org, NS, agent, key) for agent, key in asked
    ]
    assert found == main


async def test_the_stacks_knowledge_read_ranks_as_mains_semantic_leg(
    shards: Shards, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The memory stack's knowledge read of the copied namespace serves the passages main's
    semantic leg serves (`stack_knowledge.collect`'s ordinary read), in the same order, with
    the same text, revision and class; the query's vector leans on three chunks by
    falling weights, so the order does not rest on the copy's int8 rounding."""
    org = unique_org("cutover-stack")
    f = await _populate(org)
    assert await content_cutover.cutover_org(org) == sorted([NS, f.mirror])
    # Chunk 0 of the edited, renamed and crawled documents' served versions.
    leaning = [(f.v + 10, 0, 1.0), (f.v + 40, 0, 0.7), (f.v + 50, 0, 0.45)]
    query = np.sum([w * np.array(_vector(v % 1000 + i)) for v, i, w in leaning], axis=0)
    vector = [float(x) for x in query / np.linalg.norm(query)]

    async def documents_vector(text: str, model: str, *, reads: Any) -> list[float]:
        parsed = parse_prefix_label(model)
        assert parsed is not None
        return project(vector, parsed[0])

    monkeypatch.setattr(content_embedding, "documents_vector", documents_vector)
    parsed = parse_prefix_label(settings.content_provider_model())
    assert parsed is not None

    async def ranked(size: int) -> list[ChunkHit]:
        return await search.hybrid_search(HybridSearchQuery(org, (NS,), parsed[1], vector, size))

    with _person(org):
        main, _ = await pg_serving.served_search(org, ranked, 3)
    found, coverage = await stack_knowledge.content_ranked(org, NS, "plan", 3, principals())
    assert coverage == []
    served = [(h.source_uri, h.chunk_idx, h.content, h.revision, h.source_class) for h in main]
    assert [(h.source_uri, h.chunk_idx) for h in main] == [
        ("doc://edited", 0),
        ("doc://renamed", 0),
        ("doc://crawled", 0),
    ]
    assert [
        (h.source_uri, h.chunk_idx, h.content, h.revision, h.source_class) for h in found
    ] == served


async def test_a_slice_above_the_exhaustive_threshold_is_trained_before_it_is_coded(
    shards: Shards, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "content_exhaustive_rows", 2)
    org = unique_org("cutover-train")
    await _populate(org)
    assert await content_cutover.cutover_namespace(org, NS)
    entry = await _entry(org)
    coded = sum((await _versions(entry, "vector_codes")).values())
    complete = await _shard_rows(
        entry,
        "SELECT generation, rows FROM vector_centres WHERE org_id = {org_id:UInt64} "
        "AND ns_id = {ns_id:UInt64} AND complete = 1",
    )
    assert [(int(r["generation"]), int(r["rows"])) for r in complete] == [(1, coded)]
    lists = await _shard_rows(
        entry,
        "SELECT DISTINCT bitShiftRight(list, 24) AS generation FROM vector_codes "
        "WHERE org_id = {org_id:UInt64} AND ns_id = {ns_id:UInt64}",
    )
    assert [int(r["generation"]) for r in lists] == [1]


async def test_the_copy_reads_main_past_the_guard_and_a_stale_reader_raises(
    shards: Shards, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With the guard on the tables content shards replace registered: the copy still reads
    main's document tables, while a reader of `loom.chunks` outside it raises instead of
    answering empty, and a content shard's own `chunk_terms` reads as before."""
    org = unique_org("cutover-guard")
    await _populate(org)
    monkeypatch.setattr(
        ch, "_STATEMENT_GUARDS", [*ch._STATEMENT_GUARDS, shard_replaced_tables.guard]
    )
    assert await content_cutover.cutover_namespace(org, NS)
    cell = ch.get_client()
    with pytest.raises(shard_replaced_tables.ContentTableInPostgresMode):
        await cell.query_all(
            "SELECT count() AS n FROM loom.chunks WHERE org = {org:String}", {"org": org}
        )
    with pytest.raises(shard_replaced_tables.ContentTableInPostgresMode):
        await cell.insert("loom.documents", [{"org": org, "namespace": NS, "source_uri": "x"}])
    entry = await _entry(org)
    [row] = await _shard_rows(
        entry,
        "SELECT count() AS n FROM chunk_terms WHERE org_id = {org_id:UInt64} "
        "AND ns_id = {ns_id:UInt64}",
    )
    assert int(row["n"]) > 0


# -- the rest of the copy, the runner, step 8 and step 9 ------------------------------------

UPLOADED, HELD = b"uploaded file bytes", b"held file bytes"


class Carried:
    """What `_populate_carried` wrote beside `_populate`'s documents: the originals' shas,
    the erasure that waits on hold 1, and the content key of a memory."""

    def __init__(self, named: str, held: str, erasure: uuid.UUID, memory_key: uuid.UUID) -> None:
        self.named = named
        self.held = held
        self.erasure = erasure
        self.memory_key = memory_key


def _dataset(
    org: str, uri: str, doc_version: int, dataset_id: str, **fields: Any
) -> dict[str, Any]:
    """A catalog row of `uri`'s dataset `dataset_id` at `doc_version`, every column set,
    `fields` in place of the defaults they name."""
    columns: dict[str, Any] = {
        "snapshot_id": 1,
        "revision": 1,
        "table_id": "t1",
        "position": 0,
        "name": dataset_id,
        "sheet": "",
        "row_start": 0,
        "row_end": 1,
        "schema": "[]",
        "schema_state": "inferred",
        "clarifications": "[]",
        "row_count": 1,
        "rejected_rows": 0,
        "rejected": "[]",
        "complete": True,
        "artifact_sha256": "",
        "agent": "importer",
        "user_id": "ana",
        "session_id": "-",
        "actor": "",
        "source_class": "",
    }
    return dataset_store.dataset_row(
        org=org,
        namespace=NS,
        source_uri=uri,
        dataset_id=dataset_id,
        doc_version=doc_version,
        **{**columns, **fields},
    )


async def _populate_datasets(org: str, f: Fixture) -> None:
    """The catalog as the Postgres authority keeps it: an approval Postgres committed over
    ClickHouse's stale projection, a row ClickHouse alone holds (an older build wrote it), a
    row whose projection failed, and a row ClickHouse holds newer than Postgres's; and a
    row of the approved dataset's snapshot."""
    cell = ch.get_client()
    stale = _dataset(org, "doc://edited", f.v + 10, "approved")
    approved = dataset_store.dataset_row(stale, approved_by="ana", schema_state="approved")
    older = _dataset(org, "doc://renamed", f.v + 40, "newer", name="as Postgres holds it")
    newer = dataset_store.dataset_row(older, name="as ClickHouse holds it")
    await pg_datasets.upsert(
        [approved, older, _dataset(org, "doc://hidden", f.v + 30, "unprojected")]
    )
    await cell.insert(
        "datasets", [stale, newer, _dataset(org, "doc://renamed", f.v + 40, "older build")]
    )
    await cell.insert(
        "dataset_rows",
        [
            {
                "org": org,
                "namespace": NS,
                "dataset_id": "approved",
                "snapshot_id": 1,
                "row_id": 0,
                "source_uri": "doc://edited",
                "doc_version": f.v + 10,
                "s1": "a cell",
            }
        ],
    )


async def _populate_links_and_marks(org: str) -> None:
    """A code anchor, a link to the renamed document with its target row, an item's
    derivation, the renamed document's mark and open mark, and an item the hidden document
    holds back: keys with enums and UUIDs among their columns."""
    cell = ch.get_client()
    ids = {"org": org, "namespace": NS}
    await cell.insert(
        "document_anchors",
        [
            {
                **ids,
                "code_namespace": "code",
                "path": "src/plan.py",
                "qualified_name": "plan.ship",
                "source_uri": "doc://edited",
                "anchor_key": "k1",
                "section_key": "s1",
                "section_path": ["Plan"],
                "channel": "inline",
                "kind": "symbol",
                "declared": "plan.ship",
                "cited_names": ["plan.ship"],
                "state": "fresh",
                "version": 1,
            }
        ],
    )
    # The cell's view of the links fills their targets.
    await cell.insert(
        "document_links",
        [
            {
                **ids,
                "source_uri": "doc://edited",
                "kind": "rests_on",
                "edge_id": uuid.uuid4(),
                "declared_by": "field",
                "target_namespace": NS,
                "target_uri": "doc://renamed",
                "target_key": 42,
                "state": "live",
                "version": 1,
            }
        ],
    )
    await cell.insert(
        "item_derivations",
        [
            {
                **ids,
                "source_uri": "doc://edited",
                "revision": 2,
                "content_sha256": "sha",
                "state": "current",
                "counts": {},
                "actor": "agent:deriver",
            }
        ],
    )
    mark = {
        **ids,
        "source_uri": "doc://renamed",
        "section_key": "s1",
        "cause": "code",
        "mark_id": uuid.uuid4(),
        "section_path": ["Kept"],
        "worst_state": "changed",
        "parts": '[{"part": 1}]',
        "opened_at": _now(),
        "changed_at": _now(),
        "version": 1,
    }
    await cell.insert("document_marks", [{**mark, "open": 1}])
    await cell.insert("document_open_marks", [mark])
    await cell.insert(
        "knowledge_held_items",
        [
            {
                **ids,
                "source_uri": "doc://hidden",
                "match_hmac": "m1",
                "item_id": "i1",
                "placeholder_ref": "p1",
                "kind": "email",
                "revision": 1,
                "preview": "ana@example.com",
            }
        ],
    )


async def _populate_carried(org: str, f: Fixture) -> Carried:
    """Beside `_populate`'s documents of `NS`, a row of every per-document table: a parse
    of the hidden document and one of an address with no head, a turn and a facet of the
    edited document, two mark events of the renamed one under one key, the catalog
    (`_populate_datasets`) and the links and marks (`_populate_links_and_marks`); an
    uploaded document's original and an original no version names, hold 1 on the edited
    document with a user erasure waiting on it and hold 2 on the renamed one, the
    namespace's centroids of the documents class and of the memory class, and the content
    keys of the edited document and of a memory."""
    cell = ch.get_client()
    ids = {"org": org, "namespace": NS}
    await _populate_datasets(org, f)
    await _populate_links_and_marks(org)
    parse = {**ids, "doc_version": f.v + 30, "version": 1, "revision": 1, "scope_ref": "parse ref"}
    await cell.insert(
        "document_parses",
        [
            {**parse, "source_uri": "doc://hidden"},
            {**parse, "source_uri": "doc://nowhere"},
        ],
    )
    await cell.insert(
        "discussion_turns",
        [
            {
                **ids,
                "source_uri": "doc://edited",
                "revision": 2,
                "doc_id": uuid.uuid4(),
                "kind": "meeting",
                "item_type": "call",
                "time_precision": "day",
                "topic": "roadmap",
                "turn_speaker": ["Ana"],
                "speaker_keys": ["ana"],
                "version": 1,
            }
        ],
    )
    await cell.insert(
        "document_facets",
        [
            {
                **ids,
                "source_uri": "doc://edited",
                "field": "team",
                "value": "Finance",
                "value_type": "keyword",
                "rule_id": "r1",
                "revision": 2,
                "actor": "human:ana",
                "source_class": "",
                "version": 1,
            }
        ],
    )
    mark = uuid.uuid4()
    event = {
        **ids,
        "source_uri": "doc://renamed",
        "day": datetime.now(UTC).date(),
        "mark_id": mark,
        "at": _now(),
        "cause": "code",
        "opened_at": _now(),
    }
    await cell.insert(
        "document_mark_events", [{**event, "event": "opened"}, {**event, "event": "closed"}]
    )
    named = await blobs.put(org, NS, UPLOADED, uploader="ana")
    held = await blobs.put(org, NS, HELD, uploader="bo")
    text = "uploaded file\n"
    await _document(org, NS, "doc://upload", f.v + 70, text, revision=1, blob_path=named)
    await _main_chunks(org, "doc://upload", f.v + 70, text, revision=1)
    await _main_head(org, "doc://upload", f.v + 70, text, revision=1, chunks=f.v + 70)
    await _hold(org, 1, Target("document", "doc://edited"))
    await _hold(org, 2, Target("document", "doc://renamed"))
    erasure = uuid.uuid4()
    await cell.insert(
        "erasure_hold_waits",
        [
            {
                **ids,
                "erasure_id": erasure,
                "source_uri": "doc://edited",
                "user_id": "bo",
                "scope_type": "user_id",
                "hold_ids": [1],
                "state": "waiting",
                "version": time.time_ns(),
            }
        ],
    )
    centroid = {**ids, "embedding_model": "m", "generation": 1, "cid": 0, "rows": 1}
    await cell.insert(
        "vector_centroids",
        [
            {**centroid, "vector_class": "documents", "centroid": [0.5] * 4},
            {**centroid, "vector_class": "memory", "centroid": [0.5] * 4},
        ],
    )
    memory_key = uuid.uuid4()
    async with pg.transaction() as conn:
        await content_keys.keys_for(
            conn, [(org, NS, name_key_id("doc://edited")), (org, NS, memory_key)]
        )
    return Carried(named, held, erasure, memory_key)


async def _hold(org: str, hold_no: int, *targets: Target, released: bool = False) -> None:
    """A hold of `targets` in the cell's table and its Postgres record, as a placement, or
    with `released` a release, writes it."""
    now = naive_utc_now_ms()
    hold = Hold(
        org=org,
        namespace=NS,
        hold_no=hold_no,
        state="released" if released else "active",
        reason="matter",
        targets=targets,
        placed_by="human:ann",
        placed_at=now,
        updated_by="human:ann",
        updated_at=now,
        released_by="human:ann" if released else "",
        released_at=now if released else None,
        erased_at=None,
        version=time.time_ns(),
    )
    await hold_store.write(hold_row(hold))


def _backups(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Step 8's backups, each complete once started, and step 9's truncations, recorded in
    the order they run: the cell is every test's, so none is emptied."""
    events: list[str] = []
    taken: dict[int, datetime] = {}

    async def back_up(shard: Shard, _dest: Any, _result: Any, _since: datetime) -> None:
        events.append(f"backup {shard.shard}")
        taken[shard.shard] = datetime.now(UTC)

    async def backed_up_since(shard: int, since: datetime) -> bool:
        return shard in taken and taken[shard] > since

    async def truncate(table: str) -> None:
        events.append(f"truncate {table}")

    monkeypatch.setattr(content_backups, "back_up", back_up)
    monkeypatch.setattr(content_backups, "backed_up_since", backed_up_since)
    monkeypatch.setattr(store, "truncate", truncate)
    monkeypatch.setattr(settings, "content_backup_destination", "http://127.0.0.1:1/bkt/cutover")
    monkeypatch.setattr(content_cutover_run, "POLL_S", 0.01)
    return events


async def _document_key(entry: Entry, uri: str, version: int) -> content_seal.DocumentKey:
    c = await content_directory.writer_client(entry.shard_of_bucket(0))
    found = await store.version_keys(c, entry.org_id, entry.ns_id, [doc_address(uri)])
    [kept] = [v for v in found[doc_address(uri)] if v.content_version == version]
    keys = await content_cutover._document_keys(entry, [kept])
    return keys[(kept.source_id, kept.key_no, kept.wrapped_key)]


async def _count(sql: str, **params: Any) -> int:
    row = await ch.get_client().query_one(sql, params)
    return int((row or {"n": 0})["n"])


async def test_the_runner_carries_every_table_then_drops_only_after_a_verified_backup(
    shards: Shards, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The runner on a populated cell: a row of every per-document table carried under its
    copied versions, sealed where the shard seals it, a row of an address with no head left
    out and rows tying on their key kept, and the catalog as Postgres serves it; the
    originals sealed under source 0's key, or under each hold's for the one no version
    names; the holds' kept keys and the user erasure waiting on hold 1 carried; then, once
    every shard's backup verified, main's wait written done, its originals,
    documents-class centroids and document content keys deleted, every table of the guard
    emptied and the Postgres tables dropped."""
    org = unique_org("cutover-run")
    f = await _populate(org)
    carried = await _populate_carried(org, f)
    events = _backups(monkeypatch)
    # A page of one row: every table is paged past the key of its last row.
    monkeypatch.setattr(settings, "content_cutover_page_members", 1)
    monkeypatch.setattr(
        ch, "_STATEMENT_GUARDS", [*ch._STATEMENT_GUARDS, shard_replaced_tables.guard]
    )

    report = await content_cutover_run.run()

    entry = await _entry(org)
    assert report.finished and set(report.backed_up) == set(entry.shard_ids())
    assert quoted_scope(org, NS) in report.copied
    assert await _carried_counts(entry) == {
        "datasets": 4,
        "dataset_rows": 1,
        "discussion_turns": 1,
        "document_anchors": 1,
        # The cell's view of the facets fills their items.
        "document_facet_items": 1,
        "document_facets": 1,
        "document_link_targets": 1,
        "document_links": 1,
        "document_mark_events": 2,
        "document_marks": 1,
        "document_open_marks": 1,
        "document_parses": 1,
        "item_derivations": 1,
        "knowledge_held_items": 1,
    }
    await _check_datasets(entry)
    await _check_sealed(entry, f)
    [parse] = await _shard_rows(
        entry,
        "SELECT doc_key, content_version, scope_ref_enc FROM document_parses "
        "WHERE org_id = {org_id:UInt64} AND ns_id = {ns_id:UInt64}",
    )
    assert int(parse["content_version"]) == f.v + 30
    document = await _document_key(entry, "doc://hidden", f.v + 30)
    at = content_seal.place(
        "document_parses",
        "scope_ref_enc",
        entry.org_id,
        entry.ns_id,
        doc_address("doc://hidden"),
        f.v + 30,
    )
    assert content_seal.unseal(parse["scope_ref_enc"], document, at) == "parse ref"
    async with pg.connection() as conn:
        speaker = await source_keys.speaker_key(conn, org)
    assert speaker is not None
    [facet] = await _shard_rows(
        entry,
        "SELECT value, value_enc FROM document_facets "
        "WHERE org_id = {org_id:UInt64} AND ns_id = {ns_id:UInt64}",
    )
    assert facet["value"] == content_seal.speaker_hmacs(speaker, ["Finance"])[0]
    assert "Finance" not in facet["value_enc"]
    [turn] = await _shard_rows(
        entry,
        "SELECT speaker_keys FROM discussion_turns "
        "WHERE org_id = {org_id:UInt64} AND ns_id = {ns_id:UInt64}",
    )
    assert list(turn["speaker_keys"]) == content_seal.speaker_hmacs(speaker, ["ana"])

    await _check_originals(entry, carried)
    held = await _shard_rows(
        entry,
        "SELECT count() AS n FROM held_keys WHERE org_id = {org_id:UInt64} "
        "AND ns_id = {ns_id:UInt64} AND hold_no = 1 AND doc_key = {doc:FixedString(16)}",
        doc=doc_address("doc://edited"),
    )
    assert int(held[0]["n"]) > 0
    waits = await _shard_rows(
        entry,
        "SELECT hold, toString(erasure) AS erasure, hex(doc_key) AS doc FROM hold_waits "
        "WHERE org_id = {org_id:UInt64} AND ns_id = {ns_id:UInt64}",
    )
    assert [(int(w["hold"]), w["erasure"], w["doc"].lower()) for w in waits] == [
        (1, str(carried.erasure), doc_address("doc://edited").hex())
    ]

    # Step 9 ran only once every shard's backup verified.
    truncated = [e.removeprefix("truncate ") for e in events if e.startswith("truncate ")]
    assert truncated == sorted(shard_replaced_tables.GUARDED)
    assert max(i for i, e in enumerate(events) if e.startswith("backup ")) < events.index(
        f"truncate {truncated[0]}"
    )
    [wait] = await ch.get_client().query_all(
        "SELECT state FROM loom.erasure_hold_waits FINAL WHERE org = {org:String} "
        "AND erasure_id = {e:UUID}",
        {"org": org, "e": str(carried.erasure)},
    )
    assert wait["state"] == "done"
    assert await pg.fetchval("SELECT count(*) FROM loom.document_catalog WHERE org = $1", org) == 0
    bytes_left = "SELECT count() AS n FROM loom.document_blobs WHERE org = {org:String}"
    assert await _count(bytes_left, org=org) == 0
    classes = await ch.get_client().query_all(
        "SELECT vector_class FROM loom.vector_centroids WHERE org = {org:String}", {"org": org}
    )
    assert [r["vector_class"] for r in classes] == ["memory"]
    keys = await pg.fetch("SELECT key_id FROM loom.content_keys WHERE org = $1", org)
    assert [r["key_id"] for r in keys] == [carried.memory_key]
    assert await pg.fetchval("SELECT to_regclass('loom.knowledge_heads')") is None
    assert await store.record(store.FINISHED) == pg_cursors.DONE
    # A run after the last one does nothing.
    events.clear()
    assert (await content_cutover_run.run()).finished and events == []


async def _carried_counts(entry: Entry) -> dict[str, int]:
    c = await content_directory.writer_client(entry.shard_of_bucket(0))
    found = await store.counts(c, entry.org_id, entry.ns_id, content_cutover.CARRIED_TABLES)
    return dict(found["carried"])


async def _check_datasets(entry: Entry) -> None:
    """The catalog as `datasets.at_version` serves it: Postgres's approval over the stale
    projection, the row only ClickHouse holds, the one whose projection failed, and
    ClickHouse's row where it is newer."""
    rows = await _shard_rows(
        entry,
        "SELECT dataset_id, name, approved_by FROM datasets "
        "WHERE org_id = {org_id:UInt64} AND ns_id = {ns_id:UInt64} ORDER BY dataset_id",
    )
    assert [(r["dataset_id"], r["name"], r["approved_by"]) for r in rows] == [
        ("approved", "approved", "ana"),
        ("newer", "as ClickHouse holds it", ""),
        ("older build", "older build", ""),
        ("unprojected", "unprojected", ""),
    ]


async def _check_sealed(entry: Entry, f: Fixture) -> None:
    """A sealed column of the anchors, the marks, the open marks and the held items opens
    under the document key of the version the row was carried under, at the place its row
    key names, and none holds its text plain."""
    for table, column, uri, version, value in (
        ("document_anchors", "declared", "doc://edited", f.v + 10, "plan.ship"),
        ("document_marks", "section_path", "doc://renamed", f.v + 45, ["Kept"]),
        ("document_open_marks", "parts", "doc://renamed", f.v + 45, '[{"part": 1}]'),
        ("knowledge_held_items", "preview", "doc://hidden", f.v + 30, "ana@example.com"),
    ):
        rest = [c for c in cb.PER_DOCUMENT[table] if c not in ("doc_key", "content_version")]
        [row] = await _shard_rows(
            entry,
            f"SELECT content_version, {column}_enc AS sealed, {', '.join(rest)} FROM {table} "
            "WHERE org_id = {org_id:UInt64} AND ns_id = {ns_id:UInt64}",
        )
        assert int(row["content_version"]) == version, table
        document = await _document_key(entry, uri, version)
        key = [str(row[c]) if isinstance(row[c], uuid.UUID) else row[c] for c in rest]
        at = content_seal.place(
            table, f"{column}_enc", entry.org_id, entry.ns_id, doc_address(uri), version, *key
        )
        assert content_seal.unseal(row["sealed"], document, at) == value, table


async def _check_originals(entry: Entry, carried: Carried) -> None:
    """The uploaded document's original sealed under the namespace's source-0 key, the one
    no version names under hold 1's key and again under hold 2's, each naming its
    uploader."""
    rows = await _shard_rows(
        entry,
        "SELECT toString(sha256) AS sha, hold_no, part, hex(data) AS data, user_id FROM document_blobs "
        "WHERE org_id = {org_id:UInt64} AND ns_id = {ns_id:UInt64} ORDER BY hold_no",
    )
    assert [(r["sha"], int(r["hold_no"]), r["user_id"]) for r in rows] == [
        (carried.named, 0, "ana"),
        (carried.held, 1, "bo"),
        (carried.held, 2, "bo"),
    ]
    async with pg.transaction() as conn:
        [(_, source)] = (
            await source_keys.writer_keys(conn, entry.org, [(NS, DIRECT)], registered=True)
        ).values()
        holds = await hold_keys.unwrapped(conn, entry.org, NS, [1, 2])
    _, sealing = content_seal.subkeys(source)
    named, *held = rows
    at = content_seal.original_place(entry.org_id, entry.ns_id, carried.named, 0, 0)
    assert content_seal.open_original(bytes.fromhex(named["data"]), sealing, at) == UPLOADED
    for row in held:
        hold_no = int(row["hold_no"])
        at = content_seal.original_place(entry.org_id, entry.ns_id, carried.held, hold_no, 0)
        key = content_seal.hold_sealing_key(holds[hold_no])
        assert content_seal.open_original(bytes.fromhex(row["data"]), key, at) == HELD


async def _one_document(
    org: str, uri: str = "doc://only", text: str = "only text\n", ns: str = NS
) -> None:
    v = time.time_ns()
    await _main_version(org, uri, v, text, revision=1, ns=ns)
    await _main_head(org, uri, v, text, revision=1, chunks=v, ns=ns)


async def test_a_killed_run_resumes_past_what_it_verified(
    shards: Shards, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A run stopped in its second org's copy starts again at that org: the first org's
    namespace, verified, is not copied again, and the run ends."""
    first, second = sorted([unique_org("cutover-kill"), unique_org("cutover-kill")])
    for org in (first, second):
        await _one_document(org)
    _backups(monkeypatch)
    copy = content_cutover.cutover_namespace

    async def killed(org: str, namespace: str) -> bool:
        if org == second:
            raise RuntimeError("killed")
        return await copy(org, namespace)

    monkeypatch.setattr(content_cutover, "cutover_namespace", killed)
    with pytest.raises(RuntimeError, match="killed"):
        await content_cutover_run.run()
    assert await store.verified(first) == {NS} and await store.verified(second) == set()

    copied: list[str] = []
    copy_one = content_cutover.copy_namespace

    async def spied(
        c: ch.ContentShardClient, entry: Entry, shard: int, waiting: Sequence[Mapping[str, Any]]
    ) -> None:
        copied.append(entry.org)
        await copy_one(c, entry, shard, waiting)

    monkeypatch.setattr(content_cutover, "cutover_namespace", copy)
    monkeypatch.setattr(content_cutover, "copy_namespace", spied)
    report = await content_cutover_run.run()
    assert copied == [second] and report.finished


async def test_copies_started_together_copy_once_and_wait_for_the_end(
    shards: Shards, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Two copies started at once, as two processes that boot together run them: one takes
    the `content-cutover` lease and copies, the other waits until the end is recorded and
    copies nothing, and both return that end."""
    org = unique_org("cutover-boot")
    await _one_document(org)
    monkeypatch.setattr(content_cutover_run, "POLL_S", 0.05)
    reports = await asyncio.gather(content_cutover_run.copy(), content_cutover_run.copy())
    assert sorted(r.copied for r in reports) == [[], [quoted_scope(org, NS)]]
    ended = datetime.fromisoformat(await store.record(store.COPIED))
    assert [r.copied_at for r in reports] == [ended, ended]
    assert await store.verified(org) == {NS}


async def test_step_9_refuses_before_the_copy_ended_and_every_shard_backed_up(
    shards: Shards, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Step 9 with every org's namespaces copied but no run's record that the copy ended
    for every org, then with that record and no shard's backup verified: each refuses, and
    main's tables and originals stay."""
    first, second = sorted([unique_org("cutover-refuse"), unique_org("cutover-refuse")])
    for org in (first, second):
        await _one_document(org)
    sha = await blobs.put(first, NS, UPLOADED, uploader="ana")
    _backups(monkeypatch)
    await content_cutover.cutover_org(first)
    await content_cutover.cutover_org(second)
    with pytest.raises(content_cutover_run.CutoverRefused, match="copy has not ended"):
        await content_cutover_run.finish()
    await store.set_record(store.COPIED, datetime.now(UTC).isoformat())
    with pytest.raises(content_cutover_run.CutoverRefused, match="no verified backup"):
        await content_cutover_run.finish()
    assert await pg.fetchval("SELECT to_regclass('loom.knowledge_heads') IS NOT NULL")
    assert await pg_blobs.locate(first, NS, sha) is not None


async def test_a_namespace_made_after_the_copy_does_not_hold_step_9(
    shards: Shards, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A namespace registered after the copy ended, which holds nothing of main's and which
    no run copies: steps 8 and 9 run to their end without it."""
    org = unique_org("cutover-later")
    await _one_document(org)
    _backups(monkeypatch)

    class Stop(Exception):
        pass

    async def stopped(_copied_at: datetime) -> list[int]:
        raise Stop

    back_up_all = content_cutover_run.back_up_all
    monkeypatch.setattr(content_cutover_run, "back_up_all", stopped)
    with pytest.raises(Stop):
        await content_cutover_run.run()
    monkeypatch.setattr(content_cutover_run, "back_up_all", back_up_all)
    await pg.execute(
        "INSERT INTO loom.namespaces (org, namespace) VALUES ($1, $2)", org, "made-later"
    )
    report = await content_cutover_run.run()
    assert report.finished and report.copied == []
    assert await store.verified(org) == {NS}


async def test_unverified_names_the_namespaces_main_holds_rows_of_with_no_mark(
    shards: Shards,
) -> None:
    """The namespaces of every org that main holds a document head or a sync member of and
    that have no verified copy: not a verified one, a registered one with neither, or one
    with a sync head alone, as a namespace on its shard from the start keeps."""
    org, other = sorted([unique_org("cutover-owed"), unique_org("cutover-owed")])
    await _one_document(org, ns="headed")
    await _one_document(org, ns="verified")
    await store.set_done(org, "verified")
    member = pg_cursors.Row(source_id=str(WIKI), value="c", members={"items": {"p": "doc://x"}})
    await pg_cursors.put(org, SYNC_STATE_CONSUMER, "synced", "wiki", member)
    head = pg_cursors.Row(source_id=str(WIKI), value="c")
    await pg_cursors.put_head(org, SYNC_STATE_CONSUMER, "on-its-shard", "wiki", head)
    await pg.execute(
        "INSERT INTO loom.namespaces (org, namespace) VALUES ($1, $2)", org, "registered"
    )
    for uri, ns in [("doc://one", "a"), ("doc://two", "a"), ("doc://one", "b")]:
        await _one_document(other, uri, ns=ns)
    owed = [(o, ns) for o, ns in await store.unverified() if o in (org, other)]
    assert owed == [(org, "headed"), (org, "synced"), (other, "a"), (other, "b")]
    assert {org, other} <= set(await store.orgs())


async def test_an_orgs_namespaces_are_found_one_probe_a_namespace(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An org's namespaces, the registered ones and those its heads name, are found by one
    primary key probe a namespace under the custom and the generic plan: the statement
    reads a few buffers, not the org's heads."""
    heads = (
        "INSERT INTO loom.knowledge_heads "
        "(org, namespace, source_uri, version, revision, deleted, user_id, row) "
        "SELECT $1, $2 || (i % 4), 'doc://' || i, 1, 1, false, 'ana', '{}' "
        "FROM generate_series(1, $3) AS i"
    )
    async with own_connection() as conn:
        await conn.execute(heads, "acme", "ns", 50_000)
        await conn.execute(heads, "other", "only", 1)
        await conn.execute(
            "INSERT INTO loom.namespaces (org, namespace) VALUES ('acme', 'registered')"
        )
        await conn.execute("ANALYZE loom.knowledge_heads")
        sent = record_statements(conn, monkeypatch)
        assert await store.namespaces("acme") == ["ns0", "ns1", "ns2", "ns3", "registered"]
        assert await store.namespaces("other") == ["only1"]
        assert await store.namespaces("none") == []
        for plan in ("force_custom_plan", "force_generic_plan"):
            nodes = await plan_nodes(conn, sent[0], plan)
            scans = [n for n in nodes if n.get("Relation Name") == "knowledge_heads"]
            assert scans and all(n["Node Type"] != "Seq Scan" for n in scans), (plan, scans)
            # Bound the pages read, not the rows returned: a probe that walks the org's
            # range and filters on the namespace still returns one row.
            root = nodes[0]
            buffers = root.get("Shared Hit Blocks", 0) + root.get("Shared Read Blocks", 0)
            assert buffers <= 40, (plan, buffers)


def _shard_writes(monkeypatch: pytest.MonkeyPatch) -> None:
    """Content writers in this process that hand a lease over at once and batch quickly."""

    async def ask_hand_over(_address: str, lease: leases.RowLease, own: str) -> Any:
        return await cw.hand_over(lease.name, lease.holder, lease.nonce, own)

    monkeypatch.setattr(writer_client, "ask_hand_over", ask_hand_over)
    monkeypatch.setattr(settings, "content_writer_batch_seconds", 0.05)


class _Stop(Exception):
    pass


async def _copied_then_stopped(monkeypatch: pytest.MonkeyPatch) -> None:
    """A run through steps 1-8 that stops before step 9."""

    async def stopped() -> None:
        raise _Stop

    finish = content_cutover_run.finish
    monkeypatch.setattr(content_cutover_run, "finish", stopped)
    with pytest.raises(_Stop):
        await content_cutover_run.run()
    monkeypatch.setattr(content_cutover_run, "finish", finish)


async def test_a_run_after_the_copy_ended_leaves_step_9_to_the_namespaces_main_names_unmarked(
    shards: Shards, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Once the copy ended, the deployment writes a document on the copied namespace's
    shard, makes a namespace on its shard with a document and a source's sync head there,
    then two rules break: main takes a document into a new namespace, and the copied
    namespace's mark is cleared. The next run copies nothing and changes no mark or record,
    and its step 9 refuses, naming both and not the one made on its shard; the served
    documents and main's tables stay."""
    _shard_writes(monkeypatch)
    org = unique_org("cutover-owed")
    await _one_document(org)
    _backups(monkeypatch)
    await _copied_then_stopped(monkeypatch)
    copied = await store.record(store.COPIED)

    entry = await _entry(org)
    written = await cw.submit(entry, [_write(entry, "doc://served", "written on its shard")])
    assert written == [None]
    made, fresh = await content_cutover._place(org, "made-since")
    assert fresh
    written = await cw.submit(made, [_write(made, "doc://fresh", "written on its shard")])
    assert written == [None]
    head = pg_cursors.Row(source_id=str(WIKI), value="c")
    await pg_cursors.put_head(org, SYNC_STATE_CONSUMER, "made-since", "wiki", head)
    await _one_document(org, "doc://later", "written on main since\n", ns="later")
    await pg.execute(
        "DELETE FROM loom.cursors WHERE org = $1 AND consumer = $2", org, store.CONSUMER
    )

    copies: list[str] = []
    copy = content_cutover.copy_namespace

    async def spied(
        c: ch.ContentShardClient, e: Entry, shard: int, waiting: Sequence[Mapping[str, Any]]
    ) -> None:
        copies.append(e.namespace)
        await copy(c, e, shard, waiting)

    monkeypatch.setattr(content_cutover, "copy_namespace", spied)
    with pytest.raises(content_cutover_run.CutoverRefused) as refused:
        await content_cutover_run.run()
    named = f"{quoted_scope(org, NS)}, {quoted_scope(org, 'later')}"
    said = str(refused.value)
    assert f"after the copy ended, 2 in all: {named};" in said
    assert "main's tables stay, since main may hold documents or sync state of them" in said
    assert "report it to Loom's maintainers on the bug form" in said
    assert copies == [] and await store.verified(org) == set()
    assert await store.record(store.COPIED) == copied
    assert "later" not in (await content_directory.resolve(org, ["later"])).placed
    assert await _entry(org) == entry and await _entry(org, "made-since") == made
    assert (await _current(entry, "doc://served")).state == "live"
    assert (await _current(made, "doc://fresh")).state == "live"
    assert await pg.fetchval("SELECT to_regclass('loom.knowledge_heads') IS NOT NULL")


async def _main_wait(
    org: str, uri: str, scope_type: str, hold_ids: Sequence[int], **row: Any
) -> uuid.UUID:
    """A waiting row of an erasure of `scope_type` on `uri` in main's
    `loom.erasure_hold_waits`, kept by the holds `hold_ids`: the erasure's id."""
    erasure = uuid.uuid4()
    await ch.get_client().insert(
        "erasure_hold_waits",
        [
            {
                "org": org,
                "namespace": NS,
                "erasure_id": erasure,
                "source_uri": uri,
                "scope_type": scope_type,
                "reference": f"erase {scope_type}",
                "hold_ids": list(hold_ids),
                "state": "waiting",
                "version": time.time_ns(),
                **row,
            }
        ],
    )
    return erasure


async def test_each_scopes_waiting_erasure_is_carried_and_finished_at_the_release(
    shards: Shards, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Main holds a user's, a namespace's and a label reach's erasure waiting on a held
    document each: the copy carries each per hold naming its scope, the namespace's with the
    versions it copied of the document and the label reach's with the version its row names,
    and verifies them by scope. While the hold is active the shard's release leg ends
    nothing and every document reads, and the namespace's document takes a new version on
    the shard. Once the hold is released, the leg ends the user's version, the namespace's
    copied versions, whose new version still reads, and the label reach's named version
    alone, whose newer version still reads, and writes every wait done with its scope; then
    step 9's settle writes each of main's rows done."""
    _shard_writes(monkeypatch)
    org = unique_org("cutover-scoped-waits")
    v = time.time_ns()
    await _main_version(org, "doc://users", v, "bo's notes\n", revision=1, user_id="bo")
    await _main_head(org, "doc://users", v, "bo's notes\n", revision=1, chunks=v, user_id="bo")
    await _main_version(org, "doc://whole", v + 1, "first plan\n", revision=1)
    await _main_version(org, "doc://whole", v + 11, "second plan\n", revision=2)
    await _main_head(org, "doc://whole", v + 11, "second plan\n", revision=2, chunks=v + 11)
    await _main_version(org, "doc://reached", v + 2, "labelled text\n", revision=1)
    await _main_version(org, "doc://reached", v + 12, "later text\n", revision=2)
    await _main_head(org, "doc://reached", v + 12, "later text\n", revision=2, chunks=v + 12)
    uris = ("doc://users", "doc://whole", "doc://reached")
    await _hold(org, 1, *(Target("document", uri) for uri in uris))
    erasures = {
        "user_id": await _main_wait(org, "doc://users", "user_id", [1], user_id="bo"),
        "namespace": await _main_wait(
            org, "doc://whole", "namespace", [1], decision_keys=["decision:d1"]
        ),
        "label_reached": await _main_wait(
            org, "doc://reached", "label_reached", [1], decision_keys=[f"version:{v + 2}"]
        ),
    }

    assert await content_cutover.cutover_namespace(org, NS)
    entry = await _entry(org)
    waits = "FROM hold_waits FINAL WHERE org_id = {org_id:UInt64} AND ns_id = {ns_id:UInt64}"
    carried = await _shard_rows(
        entry, f"SELECT hold, toString(erasure) AS erasure, scope_type, versions, done {waits}"
    )
    assert sorted(
        (str(r["scope_type"]), r["erasure"], int(r["hold"]), list(r["versions"]), int(r["done"]))
        for r in carried
    ) == [
        ("label_reached", str(erasures["label_reached"]), 1, [v + 2], 0),
        ("namespace", str(erasures["namespace"]), 1, [v + 1, v + 11], 0),
        ("user_id", str(erasures["user_id"]), 1, [], 0),
    ]
    caller = principals()

    async def text(uri: str, **read: Any) -> str | None:
        got = await shard_reads.get(org, NS, uri, caller, **read)
        return None if got.document is None else got.document.text

    async def states(uri: str) -> dict[int, str]:
        c = await content_directory.writer_client(entry.shard_of(doc_address(uri)))
        found = await shard_writes.heads_of(c, entry.org_id, entry.ns_id, [doc_address(uri)])
        return {h.content_version: h.state for h in found}

    async def finish() -> content_holds.Released:
        result = content_holds.Released()
        await content_erasure.finish_waits(result, math.inf)
        assert (result.failed, result.unreadable) == ([], 0)
        return result

    # While the hold is active the leg ends nothing.
    assert (await finish()).waits == 0
    assert await text("doc://whole") == "second plan\n"
    assert await text("doc://reached", revision=1) == "labelled text\n"
    # A version written on the shard after the copy, which no erasure asked to end.
    copied = await _current(entry, "doc://whole")
    over = Read(copied.content_version, copied.head_version)
    write = replace(_write(entry, "doc://whole", "third plan\n"), over=over, revision=3)
    assert await cw.submit(entry, [write]) == [None]
    later = (await _current(entry, "doc://whole")).content_version
    assert later > v + 11

    await _hold(org, 1, *(Target("document", uri) for uri in uris), released=True)
    assert (await finish()).waits == 3
    assert await states("doc://users") == {v: "erased"}
    assert await states("doc://whole") == {v + 1: "erased", v + 11: "erased", later: "live"}
    assert await states("doc://reached") == {v + 2: "erased", v + 12: "live"}
    assert await text("doc://users") is None
    assert await text("doc://whole") == "third plan\n"
    assert await text("doc://reached") == "later text\n"
    assert await text("doc://reached", revision=1) is None
    done = await _shard_rows(entry, f"SELECT scope_type, done {waits}")
    assert sorted((str(r["scope_type"]), int(r["done"])) for r in done) == [
        ("label_reached", 1),
        ("namespace", 1),
        ("user_id", 1),
    ]
    assert (await finish()).waits == 0

    await content_cutover_run._settle_waits(entry)
    rows = await ch.get_client().query_all(
        "SELECT scope_type, state FROM loom.erasure_hold_waits FINAL WHERE org = {org:String}",
        {"org": org},
    )
    assert sorted((str(r["scope_type"]), str(r["state"])) for r in rows) == [
        ("label_reached", "done"),
        ("namespace", "done"),
        ("user_id", "done"),
    ]


@pytest.mark.parametrize("scope_type", ["speaker", "label_reached_drafts"])
async def test_a_wait_no_shard_step_runs_refuses_the_copy(shards: Shards, scope_type: str) -> None:
    """A speaker erasure's wait, or the drafts of a label reach's, on a held document: no
    shard step runs what it keeps for the release, so the namespace is neither placed nor
    copied, no wait is carried, and main's row stays waiting."""
    org = unique_org("cutover-unrun-wait")
    await _one_document(org)
    await _hold(org, 1, Target("document", "doc://only"))
    erasure = await _main_wait(org, "doc://only", scope_type, [1])
    refusal = rf"by scope: \{{'{scope_type}': 1\}}"
    with pytest.raises(content_cutover.CutoverMismatch, match=refusal):
        await content_cutover.cutover_namespace(org, NS)
    assert NS not in (await content_directory.resolve(org, [NS])).placed
    assert not await store.done(org, NS)
    [wait] = await store.waiting(org, NS)
    assert str(wait["erasure_id"]) == str(erasure)


def _release_runs(monkeypatch: pytest.MonkeyPatch, *scope_types: str) -> list[tuple[str, str]]:
    """A stand-in for the cell's release runner of each of `scope_types` in this process,
    whose real runner needs rows of its own scope's tables: it ends what it is given and
    records the (erasure, document) pairs it ran, in order."""
    hold_waits.load_runners()
    ran: list[tuple[str, str]] = []

    async def run(
        _org: str, _namespace: str, docs: Sequence[str], *, erasure_id: str, **_: Any
    ) -> None:
        ran.extend((erasure_id, uri) for uri in docs)

    for scope_type in scope_types:
        runner = hold_waits.ReleaseRunner(run=run)
        monkeypatch.setitem(hold_waits.RELEASE_RUNNERS, scope_type, runner)
    return ran


async def _main_states(org: str) -> dict[str, str]:
    """The state of each of main's erasure wait rows of `org`, by erasure."""
    rows = await ch.get_client().query_all(
        "SELECT toString(erasure_id) AS erasure, state FROM loom.erasure_hold_waits FINAL "
        "WHERE org = {org:String}",
        {"org": org},
    )
    return {str(r["erasure"]): str(r["state"]) for r in rows}


async def _on_main(org: str, uri: str) -> dict[str, int]:
    """What main keeps of `uri`: its chunk rows, its vectors and its Postgres head."""
    params = {"org": org, "ns": NS, "uri": uri}
    where = "WHERE org = {org:String} AND namespace = {ns:String} AND source_uri = {uri:String}"
    found = {t: await _count(f"SELECT count() AS n FROM loom.{t} {where}", **params) for t in _MAIN}
    found["knowledge_heads"] = await pg.fetchval(
        "SELECT count(*) FROM loom.knowledge_heads WHERE org = $1 AND namespace = $2 "
        "AND source_uri = $3",
        org,
        NS,
        uri,
    )
    return found


_MAIN = ("chunks", "chunk_ivf")


async def _sync_states_copied() -> None:
    """The sync states' copy into Postgres has ended, as a boot leaves it: the cell's
    release runs an erasure's Postgres knowledge step only after it."""
    await pg.execute(
        "INSERT INTO loom.cursors (org, consumer, namespace, scope, value) "
        "VALUES ('', $1, '', '', $2) ON CONFLICT DO NOTHING",
        SYNC_STATE_COPY,
        pg_cursors.DONE,
    )


@pytest.mark.parametrize(
    ("scope_type", "holds"),
    [("user_id", []), ("user_id", [1]), ("namespace", []), ("namespace", [1])],
)
async def test_a_wait_the_cells_release_finishes_is_ended_by_the_copy(
    shards: Shards, scope_type: str, holds: list[int]
) -> None:
    """A user's or a namespace's erasure waiting on a hold released since, or on no hold, as
    a restore's record writes for a document no active hold covers: no served release runs
    before the copy, which runs the cell's release for the row first, with the release
    leg's own call and runner. The erasure's steps end main's copy of the document and its
    row is written done; the namespace is then placed, copied without the document and
    verified, with no wait carried."""
    await _sync_states_copied()
    org = unique_org("cutover-released-wait")
    v = time.time_ns()
    await _main_version(org, "doc://only", v, "bo's notes\n", revision=1, user_id="bo")
    await _main_head(org, "doc://only", v, "bo's notes\n", revision=1, chunks=v, user_id="bo")
    if holds:
        await _hold(org, 1, Target("document", "doc://only"), released=True)
    user = {"user_id": "bo"} if scope_type == "user_id" else {}
    erasure = await _main_wait(org, "doc://only", scope_type, holds, **user)
    assert await content_cutover.cutover_namespace(org, NS)
    assert await _main_states(org) == {str(erasure): "done"}
    assert await _on_main(org, "doc://only") == dict.fromkeys([*_MAIN, "knowledge_heads"], 0)
    assert await store.done(org, NS)
    entry = await _entry(org)
    got = await shard_reads.get(org, NS, "doc://only", principals())
    assert got.document is None
    carried = await _shard_rows(
        entry,
        "SELECT count() AS n FROM hold_waits FINAL "
        "WHERE org_id = {org_id:UInt64} AND ns_id = {ns_id:UInt64}",
    )
    assert carried == [{"n": 0}]


@pytest.mark.parametrize("scope_type", ["speaker", "label_reached_drafts"])
async def test_a_wait_no_shard_step_runs_is_ended_by_the_copy_once_released(
    shards: Shards, monkeypatch: pytest.MonkeyPatch, scope_type: str
) -> None:
    """A speaker erasure's wait, or the drafts of a label reach's, on a hold released since:
    the copy hands it to the cell's release runner of its scope before it judges the waits,
    writes its row done, and places, copies and verifies the namespace with no wait
    carried."""
    org = unique_org("cutover-released-unrun")
    await _one_document(org)
    await _hold(org, 1, Target("document", "doc://only"), released=True)
    ran = _release_runs(monkeypatch, scope_type)
    erasure = await _main_wait(org, "doc://only", scope_type, [1])
    assert await content_cutover.cutover_namespace(org, NS)
    assert ran == [(str(erasure), "doc://only")]
    assert await _main_states(org) == {str(erasure): "done"}
    assert await store.done(org, NS)


@pytest.mark.parametrize("scope_type", ["user_id", "namespace"])
async def test_a_wait_that_names_no_hold_on_a_held_document_refuses_the_copy(
    shards: Shards, scope_type: str
) -> None:
    """A waiting row with no hold on a document a hold placed since covers: the cell's
    release leaves it, and no shard row would carry it. The namespace is neither placed nor
    copied, main keeps the document, and its row stays waiting for the hold's release."""
    await _sync_states_copied()
    org = unique_org("cutover-unheld-wait")
    await _one_document(org)
    await _hold(org, 1, Target("document", "doc://only"))
    user = {"user_id": "ana"} if scope_type == "user_id" else {}
    erasure = await _main_wait(org, "doc://only", scope_type, [], **user)
    refusal = (
        rf"rows name no legal hold, which no shard would carry, by scope: \{{'{scope_type}': 1\}}"
    )
    with pytest.raises(content_cutover.CutoverMismatch, match=refusal):
        await content_cutover.cutover_namespace(org, NS)
    assert NS not in (await content_directory.resolve(org, [NS])).placed
    assert not await store.done(org, NS)
    assert await _main_states(org) == {str(erasure): "waiting"}
    assert (await _on_main(org, "doc://only"))["knowledge_heads"] == 1


async def test_step_9_runs_the_cells_release_for_a_row_made_since_the_copy(
    shards: Shards, monkeypatch: pytest.MonkeyPatch
) -> None:
    """After the copy carried a namespace erasure waiting on a held document, main takes a
    row that names no hold of another document, as a restore's record writes. The run's
    step 9 runs the cell's release, with the release leg's own call, before its settle and
    its drop: it ends main's copy of that document and writes its row done while the tables
    its runner reads stand, and its settle writes the carried row done, whose wait the shard
    holds, though its hold is still active."""
    await _sync_states_copied()
    org = unique_org("cutover-settle-unheld")
    await _one_document(org)
    await _one_document(org, "doc://free", "free text\n")
    await _hold(org, 1, Target("document", "doc://only"))
    carried = await _main_wait(org, "doc://only", "namespace", [1])
    _backups(monkeypatch)
    assert quoted_scope(org, NS) in (await content_cutover_run.copy()).copied
    unheld = await _main_wait(org, "doc://free", "namespace", [])

    assert (await content_cutover_run.run()).finished
    assert await _main_states(org) == {str(carried): "done", str(unheld): "done"}
    assert await pg.fetchval("SELECT to_regclass('loom.knowledge_heads')") is None
    # The cell's tables are every test's, so the run empties none of them: the release
    # ended the free document's rows, and the held one's stay.
    where = "WHERE org = {org:String} AND namespace = {ns:String} AND source_uri = {uri:String}"
    for uri, left in (("doc://free", False), ("doc://only", True)):
        for table in _MAIN:
            n = await _count(
                f"SELECT count() AS n FROM loom.{table} {where}", org=org, ns=NS, uri=uri
            )
            assert bool(n) == left, (uri, table)


async def test_a_wait_the_cells_release_leaves_is_refused_as_not_finished(
    shards: Shards, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """A speaker erasure's wait on a hold released since, whose release runner fails: the
    copy's release logs the failure's cause and leaves the row, and the copy refuses the
    namespace before it places it, naming the erasure as one the release did not finish,
    not as held. The check names it as one the release leg has not finished."""
    org = unique_org("cutover-release-fails")
    await _one_document(org)
    await _hold(org, 1, Target("document", "doc://only"), released=True)
    hold_waits.load_runners()

    async def fail(*_: Any, **__: Any) -> None:
        raise RuntimeError("the speaker step failed")

    monkeypatch.setitem(hold_waits.RELEASE_RUNNERS, "speaker", hold_waits.ReleaseRunner(run=fail))
    erasure = await _main_wait(org, "doc://only", "speaker", [1])
    pending = (
        f"{quoted_scope(org, NS)}: erasure {erasure} of scope speaker waits for 1 document no "
        "active legal hold keeps, and the cell's release has not finished it"
    )
    assert any(text.startswith(pending) for text in await content_cutover_check.refusals())
    refusal = (
        r"erasures no active legal hold keeps that the cell's release did not finish "
        r"\(RuntimeError\), by scope: \{'speaker': 1\}$"
    )
    with pytest.raises(content_cutover.CutoverMismatch, match=refusal):
        await content_cutover.cutover_namespace(org, NS)
    assert f"hold waits: erasure {erasure} in {NS} not finished: RuntimeError" in caplog.text
    assert NS not in (await content_directory.resolve(org, [NS])).placed
    assert await _main_states(org) == {str(erasure): "waiting"}


async def _pooled_state(shards: Shards, state: str) -> None:
    async with content_directory.writing() as w:
        for shard in shards.pooled:
            await content_directory.set_shard_state(w, shard, state)
    content_directory.clear()


async def test_the_check_names_what_the_copy_and_a_writer_would_refuse(
    shards: Shards, monkeypatch: pytest.MonkeyPatch
) -> None:
    """On a held document, main holds a speaker erasure's wait, a label reach's drafts wait,
    a user's wait and a wait that names no hold; on a document no hold covers, a wait that
    names no hold. The check names the speaker's, the drafts' and the held wait that names
    no hold, each by erasure with the hold and the step that clears it, and the free
    document's as one the release leg has not finished, but not the wait the copy carries,
    and it runs no release. The copy refuses the namespace on the same held rows, once the
    cell's release ended main's copy of the free document. The check also names no active
    pooled shard, the batch log on one ClickHouse with no replicas and the unset writer
    port. Once the hold is released, the check names each row as one the release leg has
    not finished; once the leg ran them and a pooled shard is active, the batch log
    replicated and the port set, it names nothing, and the copy verifies. The speaker's and
    the drafts' rows run through stand-in runners of their scopes; the user's and the
    namespace's through their own."""
    await _sync_states_copied()
    org = unique_org("cutover-preflight")
    await _one_document(org)
    await _one_document(org, "doc://free", "free text\n")
    await _hold(org, 1, Target("document", "doc://only"))
    erasures = {
        "speaker": await _main_wait(org, "doc://only", "speaker", [1]),
        "label_reached_drafts": await _main_wait(org, "doc://only", "label_reached_drafts", [1]),
        "user_id": await _main_wait(org, "doc://only", "user_id", [1], user_id="bo"),
        "namespace": await _main_wait(org, "doc://only", "namespace", []),
        "free": await _main_wait(org, "doc://free", "namespace", []),
    }
    ran = _release_runs(monkeypatch, "speaker", "label_reached_drafts")
    monkeypatch.setattr(settings, "content_writer_port", 0)
    await _pooled_state(shards, "closed")

    def line(scope_type: str, why: str) -> tuple[str, str]:
        erasure = str(erasures[scope_type])
        return erasure, (
            f"{quoted_scope(org, NS)}: erasure {erasure} of scope {scope_type} waits on H-1 "
            f"for 1 document, and {why}: release H-1 (`knowledge.legal_hold.release`), and "
            "the release leg finishes the erasure"
        )

    def pending(key: str, scope_type: str) -> tuple[str, str]:
        erasure = str(erasures[key])
        return erasure, (
            f"{quoted_scope(org, NS)}: erasure {erasure} of scope {scope_type} waits for 1 "
            f"document no active legal hold keeps, and {content_cutover.Refusal.UNFINISHED}: "
            "the release leg runs it on its next pass, and while it waits, the leg's log names "
            "why (`hold waits: erasure ... not finished`)"
        )

    waits = sorted(
        [
            line("speaker", content_cutover.Refusal.UNRUN),
            line("label_reached_drafts", content_cutover.Refusal.UNRUN),
            line("namespace", content_cutover.Refusal.UNHELD),
            pending("free", "namespace"),
        ]
    )
    log = (
        f"{batch_logs.TABLE} is MergeTree with 0 active replica(s): a content writer needs it "
        "on SharedMergeTree or on two or more ClickHouse replicas, so an acknowledged batch "
        "log outlives a server"
    )
    needs = [content_cutover_check.NO_POOLED, log, content_cutover_check.NO_PORT]
    assert await content_cutover_check.refusals() == [text for _, text in waits] + needs
    # The check writes nothing: no release ran, and every row still waits.
    assert ran == []
    assert set((await _main_states(org)).values()) == {"waiting"}
    assert (await _on_main(org, "doc://free"))["knowledge_heads"] == 1
    # The copy refuses on the same rows, once the cell's release ended the free one.
    unrun = r"by scope: \{'label_reached_drafts': 1, 'speaker': 1\}"
    with pytest.raises(content_cutover.CutoverMismatch, match=unrun):
        await content_cutover.cutover_namespace(org, NS)
    assert ran == []
    assert (await _main_states(org))[str(erasures["free"])] == "done"
    assert await _on_main(org, "doc://free") == dict.fromkeys([*_MAIN, "knowledge_heads"], 0)

    await _hold(org, 1, Target("document", "doc://only"), released=True)
    await _pooled_state(shards, "active")

    async def replicated(_client: Any) -> tuple[str, int]:
        return "SharedMergeTree", 0

    monkeypatch.setattr(batch_logs, "engine", replicated)
    monkeypatch.setattr(settings, "content_writer_port", 7800)
    # Each erasure on the held document is of the scope its key names.
    held = ("speaker", "label_reached_drafts", "user_id", "namespace")
    assert await content_cutover_check.refusals() == [
        text for _, text in sorted(pending(key, key) for key in held)
    ]
    # The old build's release leg runs them on its pass.
    while (await hold_waits.run_released(org, NS)).finished:
        pass
    assert await content_cutover_check.refusals() == []
    assert await content_cutover.cutover_namespace(org, NS)
    assert set((await _main_states(org)).values()) == {"done"}
    assert sorted(ran) == sorted(
        (str(erasures[scope_type]), "doc://only")
        for scope_type in ("speaker", "label_reached_drafts")
    )


async def test_a_source_hold_wraps_the_key_sealing_its_copied_document(
    shards: Shards,
) -> None:
    """Hold 1 names the wiki source and hold 2 a direct document: the copy makes both holds'
    keys and wraps the wiki key that seals the held document's copied version under hold 1's
    key, and no other key. Once the wiki source's keys are deleted, that key reads through
    hold 1's wrap and the copied head opens under it."""
    org = unique_org("cutover-source-hold")
    await _source(org, NS, "wiki", WIKI)
    v = time.time_ns()
    text = "wiki page\n"
    await _main_version(org, "doc://wiki", v, text, revision=1)
    await _main_head(org, "doc://wiki", v, text, revision=1, chunks=v, tags=[source_tag("wiki")])
    await _one_document(org, "doc://direct")
    await _hold(org, 1, Target("source", "wiki", str(WIKI)))
    await _hold(org, 2, Target("document", "doc://direct"))

    assert await content_cutover.cutover_namespace(org, NS)
    entry = await _entry(org)
    [head] = [h for h in await _heads(entry) if h["source_id"] == WIKI]
    ref = (NS, WIKI, int(head["key_no"]))
    async with pg.connection() as conn:
        wrapped = await hold_keys.kept_keys(conn, org, NS, NS, [1, 2])
        stored = await source_keys.read_keys(conn, org, [ref])
    assert wrapped == [(1, WIKI, ref[2])]
    opened = await _sealed(entry, head)
    async with pg.transaction() as conn:
        assert await source_keys.delete_source_keys(conn, org, [WIKI]) == 1
    async with pg.connection() as conn:
        assert await source_keys.read_keys(conn, org, [ref]) == stored
    assert await _sealed(entry, head) == opened


async def test_a_clickhouse_only_cell_keeps_its_rows(
    shards: Shards, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Under ClickHouse alone the runner does nothing: main's rows stay."""
    org = unique_org("cutover-ch-only")
    await _one_document(org)
    events = _backups(monkeypatch)
    monkeypatch.setattr(settings, "storage_authority", "clickhouse")
    assert await content_cutover_run.run() == content_cutover_run.Report()
    documents = "SELECT count() AS n FROM loom.documents WHERE org = {org:String}"
    assert await _count(documents, org=org) == 1
    assert events == []
    monkeypatch.setattr(settings, "storage_authority", "postgres")
    assert await store.verified(org) == set()
    assert await pg.fetchval("SELECT to_regclass('loom.knowledge_heads') IS NOT NULL")


async def test_a_shard_lost_before_its_backup_verified_is_rebuilt_and_replayed(
    shards: Shards, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A shard lost after step 7, with a write and a delete acknowledged since: step 8 stops
    on it, a restore from its backup taken before the copy ended is refused, the rebuild
    copies main's tables onto a new shard and replays the batch logs since, so the write
    reads and the deleted document does not, and the run then backs the new shard up and
    ends."""

    async def ask_hand_over(_address: str, lease: leases.RowLease, own: str) -> Any:
        return await cw.hand_over(lease.name, lease.holder, lease.nonce, own)

    monkeypatch.setattr(writer_client, "ask_hand_over", ask_hand_over)
    monkeypatch.setattr(settings, "content_writer_batch_seconds", 0.05)
    monkeypatch.setattr(content_restore, "POLL_S", 0.2)
    org = unique_org("cutover-lost")
    await _one_document(org, "doc://kept", "kept text\n")
    await _one_document(org, "doc://dropped", "dropped text\n")

    class Stop(Exception):
        pass

    async def stopped(_copied_at: datetime) -> list[int]:
        raise Stop

    back_up_all = content_cutover_run.back_up_all
    monkeypatch.setattr(content_cutover_run, "back_up_all", stopped)
    with pytest.raises(Stop):
        await content_cutover_run.run()
    monkeypatch.setattr(content_cutover_run, "back_up_all", back_up_all)

    entry = await _entry(org)
    assert await cw.submit(entry, [_write(entry, "doc://after", "written after the copy")]) == [
        None
    ]
    dropped = await _current(entry, "doc://dropped")
    over = Read(dropped.content_version, dropped.head_version)
    delete = cb.Entry("doc://dropped", Op.DELETE, over=over, content_version=over.content_version)
    assert await cw.submit(entry, [delete]) == [None]
    [lost] = entry.shard_ids()
    await _drop(lost)
    _backups(monkeypatch)
    with pytest.raises(content_cutover_run.ShardLost, match="content_cutover_run.rebuild"):
        await content_cutover_run.run()
    # As a process that reaches the shard first, such as a run at the next boot, finds it.
    await ch.disconnect_content_shard_clients()
    with pytest.raises(content_cutover_run.ShardLost, match="content_cutover_run.rebuild"):
        await content_cutover_run.run()
    # Its backup that started before the copy ended lacks the copied rows: a restore from
    # it is refused, as its dry run shows.
    early = datetime.fromisoformat(await store.record(store.COPIED)) - timedelta(minutes=1)

    async def listed(_dest: Any, _path: str) -> list[Backup]:
        return [Backup(backup_name(early, full=True), early, True, True)]

    monkeypatch.setattr(backup_store, "listed", listed)
    with pytest.raises(ShardRefused, match="before the content cutover's copy ended"):
        await content_restore.plan(lost)

    target = 0
    try:
        rebuilt = await content_cutover_run.rebuild(lost)
        target = rebuilt.target
        back = await _entry(org)
        assert back.shard_ids() == (target,) and back.state == "active"
        assert (await _current(back, "doc://after")).state == "live"
        assert (await _current(back, "doc://kept")).state == "live"
        assert (await _current(back, "doc://dropped")).state == "deleted"
        report = await content_cutover_run.run()
        assert report.backed_up == [target] and report.finished
    finally:
        if target:
            await _drop(target)


def _write(entry: Entry, uri: str, text: str) -> cb.Entry:
    segment = Segment(chunk=0, chunk_count=1, window_start=0, window_end=len(text), text=text)
    return cb.Entry(
        source_uri=uri,
        op=Op.WRITE,
        segments=(segment,),
        contexts=("",),
        group=namespace_group(entry.ns_id, DIRECT),
        revision=1,
        content_sha256=hashlib.sha256(text.encode()).hexdigest(),
        head={"user_id": "ann"},
    )


async def _current(entry: Entry, uri: str) -> cb.StoredHead:
    found = await shard_writes.heads_of(
        await content_directory.writer_client(entry.shard_of_bucket(0)),
        entry.org_id,
        entry.ns_id,
        [doc_address(uri)],
    )
    head = cb.current(found)
    assert head is not None
    return head


async def _drop(shard_id: int) -> None:
    shard = await content_directory.get_shard(shard_id)
    admin = await content_directory.warehouse_client(shard.warehouse)
    await admin.execute(f"DROP DATABASE IF EXISTS {quote_identifier(shard.database)} SYNC")


async def test_a_truncation_empties_a_table_past_the_size_limit(shards: Shards) -> None:
    """Step 9's truncation of one table, on a table of the test's own."""
    name = f"loom.cutover_truncate_{uuid.uuid4().hex[:8]}"
    cell = ch.get_client()
    await cell.execute(f"CREATE TABLE {name} (n UInt64) ENGINE = MergeTree ORDER BY n")
    try:
        await cell.execute(f"INSERT INTO {name} SELECT number FROM numbers(10)")
        await store.truncate(name)
        assert await _count(f"SELECT count() AS n FROM {name}") == 0
    finally:
        await cell.execute(f"DROP TABLE IF EXISTS {name} SYNC")

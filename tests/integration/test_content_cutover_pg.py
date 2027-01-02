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
rows than main holds or a shard that holds other rows does not verify."""

from __future__ import annotations

import contextlib
import itertools
import json
import time
import uuid
from collections.abc import AsyncIterator, Collection, Iterator, Mapping, Sequence
from datetime import UTC, datetime
from typing import Any

import numpy as np
import pytest

from server.auth.context import current_auth, set_current_auth
from server.auth.jwt import AuthInfo
from server.core import ch, content_directory, pg, pg_cursors, shard_replaced_tables
from server.core.content_directory import Entry
from server.core.hashing import sha256_document_text
from server.core.listed_names import LISTED_BYTES, quoted_name
from server.core.naming import is_mirror_name, new_mirror_name
from server.core.vectors.prefix import parse_prefix_label, project
from server.embedding import content as content_embedding
from server.knowledge.api.models_knowledge import KnowledgeOutlineInput, KnowledgeOutlineOutput
from server.knowledge.app import (
    content_cutover,
    content_search,
    document_reads,
    pg_serving,
    search,
    shard_reads,
)
from server.knowledge.app.search import ChunkHit, HybridSearchQuery
from server.knowledge.domain import content_seal
from server.knowledge.domain.access_groups import list_group, principals
from server.knowledge.domain.access_list import AccessList, from_json, to_json
from server.knowledge.domain.chunking import Chunk, chunk_document
from server.knowledge.domain.content_postings import doc_key8
from server.knowledge.domain.content_seal import DIRECT, doc_address
from server.knowledge.domain.hidden_text import HiddenSpan, passage_sha256, spans_json
from server.knowledge.domain.sources import (
    SYNC_STATE_CONSUMER,
    mirror_uri,
    source_id_tag,
    source_tag,
)
from server.knowledge.domain.vector_copy import copy_rows
from server.knowledge.store import content_cutover as store
from server.knowledge.store import (
    document_text,
    pg_documents,
    shard_documents,
    shard_heads,
    shard_segments,
    shard_sync,
    source_documents,
    source_keys,
)
from server.memory.app import assistant_learnings, stack_knowledge
from server.memory.domain.assistant_rules import SOURCE_KIND as ASSISTANT_RULE_KIND
from server.memory.store import learnings
from server.operations.base import Role
from server.settings import settings
from tests.integration._content_shards import Shards, writer_shards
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
    head holds by default (`_main_head`), and its chunks (`_main_chunks`)."""
    spans = []
    if hidden and hidden in text:
        start = text.index(hidden)
        spans = [HiddenSpan(passage_sha256(hidden), "secret", "", start, start + len(hidden))]
    hidden_json = spans_json(spans, checked=False)
    row = {"hidden_json": hidden_json, "revision": revision, "title": f"title of {uri}"}
    await _document(org, ns, uri, version, text, **row)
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
    lines = [(line, {"char_start": start}) for start, line in _chunks(text)]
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
    (None: its commit recorded none), with main's content hash of its title and text."""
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
        "VALUES ($1, $2, $3, $4, $5, $6, 'ana', $7, $8, $9)",
        org,
        ns,
        uri,
        version,
        revision,
        deleted,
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


async def _shard_rows(entry: Entry, sql: str) -> list[dict[str, Any]]:
    c = await content_directory.writer_client(entry.shard_of_bucket(0))
    return await c.query_all(sql, {"org_id": entry.org_id, "ns_id": entry.ns_id})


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

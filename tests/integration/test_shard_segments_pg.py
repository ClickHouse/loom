"""A content namespace's text read back from its shard's segments under the Postgres
authority (docs/architecture/content-shards.md#segments), on a Postgres database and content
shards of the test's own (LOOM_PG_DSN, LOOM_CH_*). A BEIR corpus that
`bench/beir_knowledge.py` fetches, chunked as the write chunks it and stored by a test
writer, reads back as each document's text and each chunk's window text; its stored segment
bytes are within 15% of its segments' text compressed and sealed alone; a read sends one
shard statement and one Postgres statement; and a version whose newest head holds no key, or
whose source key was deleted, answers as missing."""

from __future__ import annotations

import itertools
import uuid
import zlib
from collections.abc import AsyncIterator
from typing import Any

import httpx
import pytest

from bench import beir_knowledge
from server.core import content_directory, content_placement, pg, request_work
from server.core.content_directory import Entry
from server.embedding.fake import FakeNGramEmbedder
from server.knowledge.app import writes
from server.knowledge.domain import content_seal as cs
from server.knowledge.domain import segments as sg
from server.knowledge.domain.chunking import Chunk, TextShape
from server.knowledge.store import shard_segments, source_keys
from server.settings import settings
from tests.integration._content_shards import Shards, own_shards
from tests.integration._resources import unique_org

pytestmark = pytest.mark.asyncio

VERSION = 1_700_000_000_000_000_000
# A segment's sealed bytes over its text compressed alone: the nonce and the tag.
SEAL_BYTES = 28
# How far the stored segments may be from their text compressed and sealed alone: the
# JSON, heading paths and speakers that ride with the text stay within it.
WITHIN = 0.15
# The documents a request reads at once, such as a listing's page.
PAGE = 100

# A document's text and the chunks the write cuts of it, by source address.
Planned = dict[str, tuple[str, list[Chunk]]]


@pytest.fixture(scope="module")
def corpus(tmp_path_factory: pytest.TempPathFactory) -> Planned:
    """SciFact's passages as `beir_knowledge.load` reads them, from the copy in
    `bench/datasets/beir` or fetched for this run, each chunked as the write chunks it
    (`writes.chunk_text`, in the fake n-gram embedder's tokens)."""
    root = beir_knowledge.DATA_DIR / "scifact"
    if not (root / "corpus.jsonl").exists():
        try:
            root = beir_knowledge.fetch("scifact", tmp_path_factory.mktemp("beir"))
        except httpx.HTTPError as e:
            pytest.skip(f"the BEIR release did not answer: {e}")
    docs, _, _ = beir_knowledge.load(root)
    counter = FakeNGramEmbedder()
    return {
        d["source_uri"]: (
            d["content"],
            writes.chunk_text(d["content"], shape=TextShape(title=d["title"]), counter=counter),
        )
        for d in docs
    }


@pytest.fixture
async def shards(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Shards]:
    async with own_shards(monkeypatch) as found:
        yield found


async def _place(org: str, namespace: str, shard: int) -> Entry:
    async with pg.transaction() as conn:
        made = await content_directory.place(conn, org, [namespace], shard=shard)
    await content_placement.insert_placement(made)
    return made[0]


async def _source(org: str, namespace: str) -> uuid.UUID:
    source_id = uuid.uuid4()
    await pg.execute_in_transaction(
        "INSERT INTO loom.knowledge_sources "
        "(org, namespace, name, source_id, version, org_cursor, active, pending_delete) "
        "VALUES ($1, $2, $3, $4, 1, 'X', true, false)",
        org,
        namespace,
        f"src-{source_id.hex[:6]}",
        source_id,
    )
    return source_id


async def _key(org: str, namespace: str, source_id: uuid.UUID) -> tuple[int, cs.SourceKey]:
    async with pg.transaction() as conn:
        made = await source_keys.writer_keys(conn, org, [(namespace, source_id)])
    return made[(namespace, source_id)]


def _ids(entry: Entry, uri: str, version: int) -> dict[str, Any]:
    return {
        "org_id": entry.org_id,
        "ns_id": entry.ns_id,
        "doc_key": cs.doc_address(uri),
        "content_version": version,
        "org": entry.org,
        "namespace": entry.namespace,
    }


def _head(entry: Entry, uri: str, source_id: uuid.UUID, key_no: int, wrapped: bytes) -> dict:
    doc_key = cs.doc_address(uri)
    bucket = content_directory.bucket_of(int.from_bytes(doc_key[:8], "big"), entry.writer_buckets)
    return {
        **_ids(entry, uri, VERSION),
        "head_version": 1,
        "state": "live",
        "writer_bucket": bucket,
        "source_uri": uri,
        "source_id": source_id,
        "access_group": bytes(16),
        "wrapped_key": wrapped,
        "key_no": key_no,
    }


async def _write(entry: Entry, source_id: uuid.UUID, docs: Planned) -> None:
    """Each document of `docs` at `VERSION`, as a writer stores it under the source's key:
    a head holding a fresh document key wrapped under the source key, and the document's
    segments sealed under the document key."""
    key_no, key = await _key(entry.org, entry.namespace, source_id)
    wrap_key, _ = cs.subkeys(key)
    heads, rows = [], []
    for uri, (text, chunks) in docs.items():
        document = cs.new_document_key()
        heads.append(_head(entry, uri, source_id, key_no, cs.wrap(wrap_key, document)))
        ids = _ids(entry, uri, VERSION)
        found = sg.of_chunks(text, chunks)
        sealed = sg.seal(found, document, entry.org_id, entry.ns_id, ids["doc_key"], VERSION)
        rows += [{**ids, **r} for r in sealed]
    client = await content_directory.client(entry.shard_of_bucket(0))
    await client.insert("heads", heads)
    await client.insert("segments", rows)


def _at(docs: Planned) -> dict[str, tuple[int, bool]]:
    return {uri: (VERSION, False) for uri in docs}


async def test_a_corpus_reads_back_as_its_text_and_its_windows(
    shards: Shards, corpus: Planned, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Every document of the corpus reads back as its text, every chunk's window as its
    chunk's text, from segments whose stored bytes are within `WITHIN` of their text
    compressed and sealed alone; the read of a page of its documents sends one shard
    statement and one Postgres statement."""
    org = unique_org("segments-beir")
    entry = await _place(org, "papers", shards.pooled[0])
    await _write(entry, cs.DIRECT, corpus)
    at = _at(corpus)
    read = await shard_segments.segments_at(org, "papers", at)
    assert read.keys() == corpus.keys()
    for uri, (text, chunks) in corpus.items():
        assert sg.join(read[uri]) == text, uri
        windows = [sg.window_text(read[uri], i) for i in range(len(chunks))]
        assert windows == [c.text for c in chunks], uri

    texts = await shard_segments.text_at(org, "papers", at)
    assert {u: t["content"] for u, t in texts.items()} == {u: t for u, (t, _) in corpus.items()}
    # A page of documents, as a request reads them, takes one statement on each side once
    # the process holds the directory's rows, which it checks only now and then.
    monkeypatch.setattr(settings, "acl_watermark_max_stale_seconds", 7200)
    monkeypatch.setattr(settings, "acl_watermark_poll_seconds", 3600)
    page = dict(itertools.islice(at.items(), PAGE))
    await shard_segments.text_at(org, "papers", page)
    bag = request_work.RequestWork()
    with request_work.bind(bag):
        assert (await shard_segments.text_at(org, "papers", page)).keys() == page.keys()
    assert (bag.ch_statements, bag.pg_statements) == (1, 1)

    client = await content_directory.client(shards.pooled[0])
    stored = await client.query_all(
        "SELECT count() AS n, sum(length(enc)) AS bytes FROM segments "
        "WHERE org_id = {org_id:UInt64} AND ns_id = {ns_id:UInt64}",
        {"org_id": entry.org_id, "ns_id": entry.ns_id},
    )
    alone = sum(
        len(zlib.compress(s.text.encode("utf-8", "surrogatepass"))) + SEAL_BYTES
        for found in read.values()
        for s in found
    )
    n, stored_bytes = int(stored[0]["n"]), int(stored[0]["bytes"])
    assert n == sum(len(chunks) for _, chunks in corpus.values())
    assert abs(stored_bytes - alone) <= WITHIN * alone, (stored_bytes / n, alone / n)


async def test_a_version_without_its_key_answers_as_missing(
    shards: Shards, corpus: Planned
) -> None:
    """A version whose newest head row holds no wrapped key (an erased one), or whose source
    key was deleted, is left out of the read; the namespace's other versions are read."""
    org = unique_org("segments-keys")
    entry = await _place(org, "papers", shards.pooled[0])
    source = await _source(org, "papers")
    some = iter(corpus.items())
    direct = dict(itertools.islice(some, 10))
    synced = dict(itertools.islice(some, 10))
    await _write(entry, cs.DIRECT, direct)
    await _write(entry, source, synced)
    at = _at({**direct, **synced})
    assert (await shard_segments.text_at(org, "papers", at)).keys() == at.keys()

    erased = next(iter(direct))
    client = await content_directory.client(shards.pooled[0])
    head = {**_head(entry, erased, cs.DIRECT, 1, b""), "head_version": 2, "state": "erased"}
    await client.insert("heads", [head])
    async with pg.transaction() as conn:
        assert await source_keys.delete_source_keys(conn, org, [source]) == 1
    left = await shard_segments.text_at(org, "papers", at)
    assert left.keys() == direct.keys() - {erased}

    async with pg.transaction() as conn:
        await source_keys.delete_namespace_keys(conn, org, ["papers"])
    assert await shard_segments.text_at(org, "papers", at) == {}

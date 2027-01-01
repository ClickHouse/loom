"""A content namespace's text read back from its shard's segments under the Postgres
authority (docs/architecture/content-shards.md#segments), on a Postgres database and content
shards of the test's own (LOOM_PG_DSN, LOOM_CH_*). Documents chunked as the write chunks
them and stored by a test writer read back as each document's text and each chunk's window
text; a page of them sends one statement on each shard that holds them and one Postgres
statement, a preview alone too; a version whose newest head holds no key, whose source key
was deleted, or whose write left out a segment answers as missing, to a preview too, and a
segment stored twice with the same bytes reads back once. A BEIR corpus that
`bench/beir_knowledge.py` fetches reads back too, and its stored segment bytes are within
15% of its segments' text compressed and sealed alone."""

from __future__ import annotations

import itertools
import uuid
import zlib
from collections.abc import AsyncIterator, Collection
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
from server.knowledge.domain.sealed_documents import PREVIEW_BYTES
from server.knowledge.store import document_text, shard_segments, source_keys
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


def _synthetic(n: int) -> Planned:
    """`n` reports with headings, each chunked as the write chunks it."""
    counter = FakeNGramEmbedder()
    docs: Planned = {}
    for i in range(n):
        text = (
            f"# Report {i}\n\n## Findings\n\n"
            + f"Finding {i} holds for every sample the survey took. " * 40
            + "\n\n## Method\n\n"
            + f"Method {i} draws its samples each week. " * 30
        )
        shape = TextShape(title=f"Report {i}")
        docs[f"doc://reports/{i}"] = (text, writes.chunk_text(text, shape=shape, counter=counter))
    return docs


@pytest.fixture
async def shards(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Shards]:
    async with own_shards(monkeypatch) as found:
        yield found


async def _place(org: str, namespace: str, shard: int) -> Entry:
    async with pg.transaction() as conn:
        made = await content_directory.place(conn, org, [namespace], shard=shard)
    await content_placement.insert_placement(made)
    return made[0]


async def _spread(org: str, namespace: str, shards: tuple[int, int]) -> Entry:
    """`namespace` placed over two shards: writer bucket 0 on the first, 1 on the second."""
    await _place(org, namespace, shards[0])
    ranges = [{"first": b, "last": b, "shard": s} for b, s in enumerate(shards)]
    await pg.execute_in_transaction(
        "UPDATE loom.content_namespaces SET shard = $3, writer_buckets = 2 "
        "WHERE org = $1 AND namespace = $2",
        org,
        namespace,
        ranges,
    )
    content_directory.clear()
    return (await content_directory.resolve(org, [namespace])).placed[namespace]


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


def _head(
    entry: Entry, uri: str, source_id: uuid.UUID, key_no: int, wrapped: bytes
) -> dict[str, Any]:
    return {
        **_ids(entry, uri, VERSION),
        "head_version": 1,
        "state": "live",
        "writer_bucket": content_directory.doc_bucket(cs.doc_address(uri), entry.writer_buckets),
        "source_uri": uri,
        "source_id": source_id,
        "access_group": bytes(16),
        "wrapped_key": wrapped,
        "key_no": key_no,
    }


async def _write(
    entry: Entry,
    source_id: uuid.UUID,
    docs: Planned,
    *,
    short: Collection[str] = (),
    resent: bool = False,
) -> None:
    """Each document of `docs` at `VERSION`, as a writer stores it under the source's key
    on the shard its writer bucket names: a head holding a fresh document key wrapped under
    the source key, and the document's segments sealed under the document key, the last
    one left out for the documents of `short`. `resent`: the segments are inserted again
    with the same bytes, as a retried insert sends them, so the shard stores each twice."""
    key_no, key = await _key(entry.org, entry.namespace, source_id)
    wrap_key, _ = cs.subkeys(key)
    heads: dict[int, list[dict[str, Any]]] = {}
    rows: dict[int, list[dict[str, Any]]] = {}
    for uri, (text, chunks) in docs.items():
        document = cs.new_document_key()
        ids = _ids(entry, uri, VERSION)
        shard = entry.shard_of(ids["doc_key"])
        head = _head(entry, uri, source_id, key_no, cs.wrap(wrap_key, document))
        heads.setdefault(shard, []).append(head)
        found = sg.of_chunks(text, chunks)
        sealed = sg.seal(found, document, entry.org_id, entry.ns_id, ids["doc_key"], VERSION)
        if uri in short:
            sealed = sealed[:-1]
        rows.setdefault(shard, []).extend({**ids, **r} for r in sealed)
    for shard, held in heads.items():
        client = await content_directory.writer_client(shard)
        await client.insert("heads", held)
        await client.insert("segments", rows[shard])
        if resent:
            # Each insert draws a token of its own, so the table's deduplication keeps both.
            await client.insert("segments", rows[shard])


def _at(docs: Planned) -> dict[str, tuple[int, bool]]:
    return {uri: (VERSION, False) for uri in docs}


async def _read_back(org: str, namespace: str, docs: Planned) -> None:
    """Every document of `docs` reads back as its text, and every chunk's window as its
    chunk's text."""
    at = _at(docs)
    read = await shard_segments.versions_at(org, namespace, at)
    assert read.keys() == docs.keys()
    for uri, (text, chunks) in docs.items():
        assert sg.join(read[uri].segments) == text, uri
        windows = [sg.window_text(read[uri].segments, i) for i in range(len(chunks))]
        assert windows == [c.text for c in chunks], uri
    texts = await document_text.shard_text_at(org, namespace, at, columns=("content",))
    assert {u: t["content"] for u, t in texts.items()} == {u: t for u, (t, _) in docs.items()}


async def _statements(
    org: str,
    namespace: str,
    at: dict[str, tuple[int, bool]],
    columns: tuple[str, ...] = ("content", "content_preview"),
) -> tuple[int, int]:
    """The ClickHouse and Postgres statements a read of `columns` of `at` sends once the
    process holds the directory's rows."""
    await document_text.shard_text_at(org, namespace, at, columns=columns)
    bag = request_work.RequestWork()
    with request_work.bind(bag):
        read = await document_text.shard_text_at(org, namespace, at, columns=columns)
        assert read.keys() == at.keys()
    return bag.ch_statements, bag.pg_statements


async def test_a_page_takes_one_statement_on_each_shard_and_one_key_statement(
    shards: Shards, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A namespace on one shard and one spread over two read back; a page of documents
    takes one statement on each shard that holds them and one Postgres statement."""
    org = unique_org("segments-page")
    docs = _synthetic(40)
    single = await _place(org, "single", shards.pooled[0])
    spread = await _spread(org, "spread", shards.pooled)
    assert {spread.shard_of(cs.doc_address(u)) for u in docs} == set(shards.pooled)
    for entry in (single, spread):
        await _write(entry, cs.DIRECT, docs)
        await _read_back(org, entry.namespace, docs)
    # The directory's rows are checked only now and then.
    monkeypatch.setattr(settings, "acl_watermark_max_stale_seconds", 7200)
    monkeypatch.setattr(settings, "acl_watermark_poll_seconds", 3600)
    assert await _statements(org, "single", _at(docs)) == (1, 1)
    assert await _statements(org, "spread", _at(docs)) == (2, 1)
    # A preview alone reads the same page in as many statements.
    assert await _statements(org, "spread", _at(docs), ("content_preview",)) == (2, 1)
    preview = await document_text.shard_text_at(
        org, "spread", _at(docs), columns=("content_preview",)
    )
    assert preview == {
        u: {"content_preview": t.encode()[:PREVIEW_BYTES].decode()} for u, (t, _) in docs.items()
    }


async def test_a_version_without_its_key_answers_as_missing(shards: Shards) -> None:
    """A version whose newest head row holds no wrapped key (an erased one), or whose source
    key was deleted, is left out of the read; the namespace's other versions are read."""
    org = unique_org("segments-keys")
    entry = await _place(org, "papers", shards.pooled[0])
    source = await _source(org, "papers")
    some = iter(_synthetic(20).items())
    direct = dict(itertools.islice(some, 10))
    synced = dict(some)
    await _write(entry, cs.DIRECT, direct)
    await _write(entry, source, synced)
    at = _at({**direct, **synced})
    assert (await document_text.shard_text_at(org, "papers", at)).keys() == at.keys()

    erased = next(iter(direct))
    client = await content_directory.writer_client(shards.pooled[0])
    head = {**_head(entry, erased, cs.DIRECT, 1, b""), "head_version": 2, "state": "erased"}
    await client.insert("heads", [head])
    async with pg.transaction() as conn:
        assert await source_keys.delete_source_keys(conn, org, [source]) == 1
    left = await document_text.shard_text_at(org, "papers", at)
    assert left.keys() == direct.keys() - {erased}

    async with pg.transaction() as conn:
        await source_keys.delete_namespace_keys(conn, org, ["papers"])
    assert await document_text.shard_text_at(org, "papers", at) == {}


async def test_a_version_missing_its_last_segment_answers_as_missing_to_a_preview_too(
    shards: Shards,
) -> None:
    """A version whose write left out its last segment row is left out of a read of its text
    and of a read of its preview alone, which does not open that row; the namespace's other
    versions are read."""
    org = unique_org("segments-short")
    entry = await _place(org, "papers", shards.pooled[0])
    docs = _synthetic(4)
    short = next(iter(docs))
    assert docs[short][1][-1].char_start >= PREVIEW_BYTES
    await _write(entry, cs.DIRECT, docs, short={short})
    for columns in (("content",), ("content_preview",)):
        read = await document_text.shard_text_at(org, "papers", _at(docs), columns=columns)
        assert read.keys() == docs.keys() - {short}, columns


async def test_a_segment_stored_twice_with_the_same_bytes_reads_back_once(
    shards: Shards,
) -> None:
    """Segments inserted twice with the same bytes, as a retried insert or a replay sends
    them, read back as each document's text: the read takes each row once."""
    org = unique_org("segments-twice")
    entry = await _place(org, "papers", shards.pooled[0])
    docs = _synthetic(3)
    await _write(entry, cs.DIRECT, docs, resent=True)
    client = await content_directory.writer_client(shards.pooled[0])
    [stored] = await client.query_all(
        "SELECT count() AS n, uniqExact(doc_key, chunk) AS chunks FROM segments "
        "WHERE org_id = {org_id:UInt64} AND ns_id = {ns_id:UInt64}",
        {"org_id": entry.org_id, "ns_id": entry.ns_id},
    )
    assert int(stored["n"]) == 2 * int(stored["chunks"]) > 0
    await _read_back(org, "papers", docs)


async def test_a_corpus_reads_back_from_segments_within_15_percent_of_its_text_sealed_alone(
    shards: Shards, corpus: Planned
) -> None:
    """Every document of the corpus reads back as its text, every chunk's window as its
    chunk's text, from segments whose stored bytes are within `WITHIN` of their text
    compressed and sealed alone."""
    org = unique_org("segments-beir")
    entry = await _place(org, "papers", shards.pooled[0])
    await _write(entry, cs.DIRECT, corpus)
    await _read_back(org, "papers", corpus)

    read = {
        u: v.segments
        for u, v in (await shard_segments.versions_at(org, "papers", _at(corpus))).items()
    }
    client = await content_directory.search_client(shards.pooled[0])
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

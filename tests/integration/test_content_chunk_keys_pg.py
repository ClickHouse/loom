"""A chunk's exact lookup keys on a content shard, on a Postgres database and content shards
of the test's own (LOOM_PG_DSN, LOOM_CH_*)
(docs/architecture/content-shards.md#postings-and-term-counts): a write whose chunks hold
keys keeps on each chunk's `chunk_terms` row the keyed HMAC of each under a subkey of the
org's speaker key, never the key, and a chunk that holds a held value's placeholder keeps
none; a deleted version's rows go at the masking pass and a restore brings them back; an
erased user's go at the masking pass; and the cutover copy keeps the keys main's chunk rows
hold."""

from __future__ import annotations

import time
from collections.abc import AsyncIterator, Sequence
from datetime import UTC, datetime
from typing import Any

import pytest

from scripts.gates.testsupport.fault_gate import directory_cases
from server.core import content_directory, pg
from server.erasure.app import content_masking
from server.knowledge.app import content_cutover, content_documents, content_erasure
from server.knowledge.app.content_documents import Text
from server.knowledge.domain import content_seal
from server.knowledge.domain.chunking import Chunk
from server.knowledge.domain.content_seal import doc_address
from server.knowledge.domain.document_gate import DocumentAdmission
from server.knowledge.domain.hidden_text import (
    HELD,
    VISIBLE,
    ChunkMark,
    HiddenSpan,
    passage_sha256,
    spans_json,
)
from server.knowledge.store import source_keys
from server.knowledge.store.documents import build_document_row
from server.settings import settings
from tests.integration._content_shards import Shards, writer_shards
from tests.integration._resources import unique_org
from tests.integration.test_content_cutover_pg import NS, _document, _main_chunks, _main_head

pytestmark = pytest.mark.asyncio

URI = "doc://kb/orders"
QUERY = "SELECT id FROM orders;\n"
PLAIN = "plain words here\n"
HELD_LINE = "token [held]\n"
TEXT = QUERY + PLAIN + HELD_LINE
KEYS = ("sql:orders", "sql:orders.id")
HELD_SHA = passage_sha256(HELD_LINE)


@pytest.fixture
async def shards(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Shards]:
    async with writer_shards(monkeypatch) as found:
        yield found


@pytest.fixture(autouse=True)
def _settings(monkeypatch: pytest.MonkeyPatch) -> None:
    """Batches sent at once, and a masking pass that takes every row written so far."""
    monkeypatch.setattr(settings, "content_writer_batch_seconds", 0.05)
    monkeypatch.setattr(settings, "knowledge_content_recount_settle_s", 0.001)


def _row(entry: content_directory.Entry, **fields: Any) -> dict[str, Any]:
    """A loom.documents row of `URI` holding `TEXT`, its last line a held value's
    placeholder, as the Postgres commit takes it."""
    start = TEXT.index(HELD_LINE)
    held = HiddenSpan(HELD_SHA, HELD, "", start, start + len(HELD_LINE))
    return dict(
        build_document_row(
            prior=None,
            org=entry.org,
            namespace=entry.namespace,
            source_uri=URI,
            content=TEXT,
            title="orders",
            revision=1,
            version=time.time_ns(),
            hidden_json=spans_json([held], checked=True),
            **fields,
        )
    )


# `TEXT` cut a line a chunk: the first holds `KEYS`, and the last, marked as holding a held
# value's placeholder, keys of its own.
CUT = Text(
    [
        Chunk(0, QUERY, char_start=0, keys=KEYS),
        Chunk(1, PLAIN, char_start=len(QUERY)),
        Chunk(2, HELD_LINE, char_start=len(QUERY + PLAIN), keys=("secret:token",)),
    ],
    marks=[VISIBLE, VISIBLE, ChunkMark(HELD, HELD_SHA, 1)],
)


async def _write(entry: content_directory.Entry, **fields: Any) -> int:
    """Write `TEXT` at `URI`; the version it wrote."""
    assert (
        await content_documents.commit([_row(entry, **fields)], over={URI: 0}, texts={URI: CUT})
        == {}
    )
    shard = await content_directory.writer_client(entry.shard_of(doc_address(URI)))
    [row] = await shard.query_all(
        "SELECT max(content_version) AS v FROM heads WHERE org_id = {org_id:UInt64} "
        "AND ns_id = {ns_id:UInt64} AND doc_key = {k:FixedString(16)}",
        {"org_id": entry.org_id, "ns_id": entry.ns_id, "k": doc_address(URI)},
    )
    return int(row["v"])


async def _keyed(entry: content_directory.Entry) -> dict[tuple[int, int], list[str]]:
    """The `keys` of each `chunk_terms` row of `URI`, by (content_version, chunk)."""
    shard = await content_directory.writer_client(entry.shard_of(doc_address(URI)))
    rows = await shard.query_all(
        "SELECT content_version, chunk, keys FROM chunk_terms WHERE org_id = {org_id:UInt64} "
        "AND ns_id = {ns_id:UInt64} AND doc_key = {k:FixedString(16)}",
        {"org_id": entry.org_id, "ns_id": entry.ns_id, "k": doc_address(URI)},
    )
    return {(int(r["content_version"]), int(r["chunk"])): list(r["keys"]) for r in rows}


async def _hmacs(org: str, keys: Sequence[str]) -> list[str]:
    async with pg.connection() as conn:
        speaker = await source_keys.speaker_key(conn, org)
    assert speaker is not None
    return content_seal.lookup_key_hmacs(speaker, keys)


async def _mask(entry: content_directory.Entry) -> None:
    await content_masking.mask_shard(entry.shard_of(doc_address(URI)), content_masking.Result())


async def test_a_writes_chunks_keep_their_keys_hmacs_and_a_held_chunk_none(
    shards: Shards,
) -> None:
    entry = await directory_cases.place(unique_org("ck-write"), "docs", shards.pooled[0])
    version = await _write(entry)
    # The held chunk has no postings and keeps no keys: it takes no row.
    assert await _keyed(entry) == {(version, 0): await _hmacs(entry.org, KEYS), (version, 1): []}
    shard = await content_directory.writer_client(entry.shard_of(doc_address(URI)))
    [row] = await shard.query_all(
        "SELECT count() AS n FROM chunk_terms WHERE org_id = {org_id:UInt64} "
        "AND ns_id = {ns_id:UInt64} AND hasAny(keys, {plain:Array(String)})",
        {"org_id": entry.org_id, "ns_id": entry.ns_id, "plain": [*KEYS, "secret:token"]},
    )
    assert int(row["n"]) == 0


async def test_a_deleted_versions_keys_go_at_the_masking_pass_and_a_restore_brings_them_back(
    shards: Shards,
) -> None:
    entry = await directory_cases.place(unique_org("ck-restore"), "docs", shards.pooled[0])
    version = await _write(entry)
    tombstone = _row(entry, superseded_at=datetime.now(UTC).replace(tzinfo=None))
    assert await content_documents.commit([tombstone], over={URI: version}) == {}
    await _mask(entry)
    assert await _keyed(entry) == {}

    back = _row(entry)
    pairs = frozenset({(URI, str(back["content_sha256"]))})
    admitted = DocumentAdmission(entry.org, entry.namespace, pairs)
    await content_documents.restore(back, admission=admitted, over=version)
    assert await _keyed(entry) == {(version, 0): await _hmacs(entry.org, KEYS), (version, 1): []}


async def test_an_erased_users_keys_go_at_the_masking_pass(shards: Shards) -> None:
    entry = await directory_cases.place(unique_org("ck-erase"), "docs", shards.pooled[0])
    version = await _write(entry, user_id="ann")
    assert (await _keyed(entry))[version, 0] == await _hmacs(entry.org, KEYS)
    assert await content_erasure.erase_user(entry.org, "ann", ["ann"]) == 1
    await _mask(entry)
    assert await _keyed(entry) == {}


async def test_the_cutover_copy_keeps_the_keys_mains_chunk_rows_hold(shards: Shards) -> None:
    org = unique_org("ck-cutover")
    v = time.time_ns()
    await _document(org, NS, URI, v, QUERY, revision=1)
    await _main_chunks(org, URI, v, QUERY, revision=1, who={"keys": list(KEYS)})
    await _main_head(org, URI, v, QUERY, revision=1, chunks=v)
    assert await content_cutover.cutover_namespace(org, NS)
    entry = (await content_directory.resolve(org, [NS])).placed[NS]
    assert await _keyed(entry) == {(v, 0): await _hmacs(org, KEYS)}

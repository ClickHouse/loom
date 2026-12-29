"""The content tier's cutover copy on a Postgres database and content shards of the test's
own (LOOM_PG_DSN, LOOM_CH_*) (docs/architecture/content-shards.md#the-cutover-copy): a
namespace's documents as main keeps them, every retained version, a deleted document, a
mirrored copy with its list, a hidden passage and a source's sync state, copied onto its
shard and verified. Each version keeps its content version as a head at epoch 0, live and
deleted versions their vectors and only live ones their code rows; a get serves the newest
and an earlier revision's text; the shard heads answer as their Postgres twins; the sync
consumer's members read the same; a copy verified is not run again, and one stopped before
it verified copies again from the start; a shard that holds other rows does not verify."""

from __future__ import annotations

import json
import time
import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from typing import Any

import numpy as np
import pytest

from server.core import ch, pg, pg_cursors
from server.core.content_directory import Entry
from server.core.vectors.prefix import parse_prefix_label
from server.knowledge.app import content_cutover, content_search, shard_reads
from server.knowledge.domain.access_groups import principals
from server.knowledge.domain.access_list import AccessList, to_json
from server.knowledge.domain.content_seal import doc_address
from server.knowledge.domain.hidden_text import HiddenSpan, passage_sha256
from server.knowledge.domain.sources import SYNC_STATE_CONSUMER, source_tag
from server.knowledge.store import content_cutover as store
from server.knowledge.store import pg_documents, shard_heads, shard_sync
from server.settings import settings
from tests.integration._content_shards import Shards, writer_shards
from tests.integration._resources import unique_org

pytestmark = pytest.mark.asyncio

NS = "docs"
SOURCE = "wiki"
SOURCE_ID = uuid.uuid4()
HIDDEN = "the vault code is 1234"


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


async def _main_version(
    org: str, uri: str, version: int, text: str, *, revision: int, hidden: str = ""
) -> None:
    """One version of `uri` as main keeps it: its `loom.documents` row and its chunks under
    the served model, each with an embedding; a chunk holding `hidden` is marked hidden."""
    parsed = parse_prefix_label(settings.content_provider_model())
    assert parsed is not None
    served = parsed[1]
    at = datetime.now(UTC).replace(tzinfo=None, microsecond=0)
    spans = []
    if hidden and hidden in text:
        start = text.index(hidden)
        spans = [HiddenSpan(passage_sha256(hidden), "secret", "", start, start + len(hidden))]
    cell = ch.get_client()
    await cell.insert(
        "documents",
        [
            {
                "org": org,
                "namespace": NS,
                "source_uri": uri,
                "version": version,
                "content": text,
                "hidden_json": json.dumps([s.to_dict() for s in spans]),
                "revision": revision,
            }
        ],
    )
    rows = []
    for i, (start, chunk) in enumerate(_chunks(text)):
        marked = hidden and hidden in chunk
        rows.append(
            {
                "org": org,
                "namespace": NS,
                "source_uri": uri,
                "chunk_idx": i,
                "content": chunk,
                "chunk_metadata": json.dumps({"char_start": start, "revision": revision}),
                "embedding_model": served,
                "embedding_dim": settings.embedding_dim,
                "embedding": _vector(version % 1000 + i),
                "doc_version": version,
                "ingested_at": at,
                "user_id": "ana",
                "hidden": int(bool(marked)),
                "hidden_reason": "secret" if marked else "",
                "hidden_passage": passage_sha256(hidden) if marked else "",
            }
        )
    await cell.insert("chunks", rows)


async def _main_head(
    org: str, uri: str, version: int, *, revision: int, deleted: bool = False, **row: Any
) -> None:
    doc = {
        "org": org,
        "namespace": NS,
        "source_uri": uri,
        "version": version,
        "revision": revision,
        "title": f"title of {uri}",
        "tags": row.pop("tags", ["kb"]),
        "user_id": "ana",
        "agent": "importer",
        "session_id": "-",
        "reach_removed": [],
        "content_sha256": f"sha-{uri}-{version}",
        "metadata": "{}",
        **row,
    }
    if deleted:
        doc["superseded_at"] = datetime.now(UTC).replace(tzinfo=None, microsecond=0)
    await pg.execute(
        "INSERT INTO loom.knowledge_heads "
        "(org, namespace, source_uri, version, revision, deleted, user_id, row) "
        "VALUES ($1, $2, $3, $4, $5, $6, 'ana', $7)",
        org,
        NS,
        uri,
        version,
        revision,
        deleted,
        pg_documents.encode_row(doc),
    )


async def _populate(org: str) -> dict[str, int]:
    """Main's documents of `org`'s namespace: an edited document (two versions), a deleted
    one, a mirrored copy of a source with its list and a hidden passage, and the source's
    sync state; each address's head version."""
    v = time.time_ns()
    await pg.execute(
        "INSERT INTO loom.knowledge_sources (org, namespace, name, source_id, version, "
        "org_cursor) VALUES ($1, $2, $3, $4, 1, '')",
        org,
        NS,
        SOURCE,
        SOURCE_ID,
    )
    await _main_version(org, "doc://edited", v, "first draft\nof the plan\n", revision=1)
    await _main_version(org, "doc://edited", v + 10, "final plan\nshipped today\n", revision=2)
    await _main_head(org, "doc://edited", v + 10, revision=2)
    await _main_version(org, "doc://gone", v + 20, "removed notes\n", revision=1)
    await _main_head(org, "doc://gone", v + 20, revision=1, deleted=True)
    mirrored = f"public intro\n{HIDDEN}\nmore text\n"
    await _main_version(org, "doc://mirror", v + 30, mirrored, revision=1, hidden=HIDDEN)
    access = to_json(
        AccessList(emails=("ana@example.com",), checked_at="2026-01-02T03:04:05+00:00")
    )
    await _main_head(
        org, "doc://mirror", v + 30, revision=1, tags=[source_tag(SOURCE)], access_json=access
    )
    row = pg_cursors.Row(
        source_id=str(SOURCE_ID),
        value="cursor-7",
        members={"items": {"page-1": "doc://mirror", "page-2": "doc://other"}},
    )
    await pg_cursors.put(org, SYNC_STATE_CONSUMER, NS, SOURCE, row)
    return {"doc://edited": v + 10, "doc://gone": v + 20, "doc://mirror": v + 30}


async def _entry(org: str) -> Entry:
    from server.core import content_directory

    return (await content_directory.resolve(org, [NS])).placed[NS]


async def _shard_rows(entry: Entry, sql: str) -> list[dict[str, Any]]:
    from server.core import content_directory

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


async def test_a_namespace_copies_every_version_and_verifies(shards: Shards) -> None:
    org = unique_org("cutover")
    newest = await _populate(org)
    edited = newest["doc://edited"]
    before_members = await pg_cursors.members(SYNC_STATE_CONSUMER, org, NS, SOURCE)

    assert await content_cutover.cutover_org(org) == [NS]
    assert await store.done(org, NS)
    entry = await _entry(org)
    assert entry.models == (settings.content_provider_model(),)

    heads = await _shard_rows(
        entry,
        "SELECT doc_key, content_version, head_version, toString(state) AS state, source_id "
        "FROM heads WHERE org_id = {org_id:UInt64} AND ns_id = {ns_id:UInt64}",
    )
    states = {(bytes(h["doc_key"]), int(h["content_version"])): h["state"] for h in heads}
    assert states == {
        (doc_address("doc://edited"), edited - 10): "superseded",
        (doc_address("doc://edited"), edited): "live",
        (doc_address("doc://gone"), newest["doc://gone"]): "deleted",
        (doc_address("doc://mirror"), newest["doc://mirror"]): "live",
    }
    assert {int(h["head_version"]) for h in heads} == {0}
    mirror_source = {h["source_id"] for h in heads if h["doc_key"] == doc_address("doc://mirror")}
    assert mirror_source == {SOURCE_ID}
    # Live and deleted versions keep their vectors; only live ones are coded.
    vectors = await _versions(entry, "vectors")
    assert set(vectors) == {k for k, s in states.items() if s in ("live", "deleted")}
    codes = await _versions(entry, "vector_codes")
    assert set(codes) == {k for k, s in states.items() if s == "live"}
    assert codes == {k: vectors[k] for k in codes}

    caller = principals()
    got = await shard_reads.get(org, NS, "doc://edited", caller)
    assert got.document is not None
    assert (got.document.text, got.document.revision) == ("final plan\nshipped today\n", 2)
    first = await shard_reads.get(org, NS, "doc://edited", caller, revision=1)
    assert first.document is not None and first.document.text == "first draft\nof the plan\n"
    # The mirrored copy admits only its list's reader.
    assert (await shard_reads.get(org, NS, "doc://mirror", caller)).document is None

    # The mirrored copy's hidden chunk keeps its mark on its vector.
    hidden = await _shard_rows(
        entry,
        "SELECT chunk, hidden, hidden_passage FROM vectors WHERE org_id = {org_id:UInt64} "
        f"AND ns_id = {{ns_id:UInt64}} AND doc_key = unhex('{doc_address('doc://mirror').hex()}') "
        "ORDER BY chunk",
    )
    assert [(int(r["chunk"]), int(r["hidden"])) for r in hidden] == [(0, 0), (1, 1), (2, 0)]
    assert await shard_sync.members(SYNC_STATE_CONSUMER, org, NS, SOURCE) == before_members

    # Verified once, it is not copied again.
    assert await content_cutover.cutover_org(org) == []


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


async def test_a_shard_holding_other_rows_does_not_verify(shards: Shards) -> None:
    org = unique_org("cutover-check")
    await _populate(org)
    await content_cutover.cutover_namespace(org, NS)
    entry = await _entry(org)
    from server.core import content_directory

    c = await content_directory.writer_client(entry.shard_of_bucket(0))
    copied = content_cutover.Copied()
    found = await store.counts(c, entry.org_id, entry.ns_id)
    copied.heads.update(found["heads"])
    copied.checksum = found["checksum"]
    copied.documents = found["documents"]
    copied.segments = found["segments"] + 1
    copied.vectors.update(found["vectors"])
    copied.coded.update(found["vector_codes"])
    copied.sync_entries = found["sync_entries"]
    with pytest.raises(content_cutover.CutoverMismatch, match="segments"):
        await content_cutover.verify(c, entry, copied)
    copied.segments -= 1
    await content_cutover.verify(c, entry, copied)


async def test_the_shard_heads_answer_as_their_postgres_twins(shards: Shards) -> None:
    """The twin-shape table: one fixture written to main's tables and copied to the shard,
    each `shard_heads` function's answer against its `pg_documents` twin's."""
    org = unique_org("cutover-twins")
    newest = await _populate(org)
    await content_cutover.cutover_namespace(org, NS)
    uris = [*sorted(newest), "doc://never"]
    held = {u: 0 for u in uris} | {"doc://edited": newest["doc://edited"]}
    # `source_link` is a column main materializes, which its head rows never hold.
    plain = ("title", "tags", "user_id", "agent", "session_id", "revision", "reach_removed")
    cases: list[tuple[str, Any, Any]] = [
        (
            "heads by columns",
            lambda m: m.heads(org, NS, uris, columns=(*plain, "content_sha256", "version")),
            None,
        ),
        ("heads by version", lambda m: m.heads(org, NS, uris, columns=("version",)), None),
        ("head_lists", lambda m: m.head_lists(org, NS, uris), None),
        # A shard keeps no plain measure of a version's text.
        (
            "head_revisions",
            lambda m: m.head_revisions(org, NS, held),
            lambda found: {u: r._replace(text_bytes=0) for u, r in found.items()},
        ),
        ("head_hashes", lambda m: m.head_hashes(org, NS, held), None),
    ]
    for name, call, shaped in cases:
        twin = await call(pg_documents)
        if shaped is not None:
            twin = shaped(twin)
        assert await call(shard_heads) == twin, name


async def test_a_slice_above_the_exhaustive_threshold_is_trained_before_it_is_coded(
    shards: Shards, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "content_exhaustive_rows", 2)
    org = unique_org("cutover-train")
    await _populate(org)
    assert await content_cutover.cutover_namespace(org, NS)
    entry = await _entry(org)
    complete = await _shard_rows(
        entry,
        "SELECT generation, rows FROM vector_centres WHERE org_id = {org_id:UInt64} "
        "AND ns_id = {ns_id:UInt64} AND complete = 1",
    )
    assert [(int(r["generation"]), int(r["rows"])) for r in complete] == [(1, 5)]
    lists = await _shard_rows(
        entry,
        "SELECT DISTINCT bitShiftRight(list, 24) AS generation FROM vector_codes "
        "WHERE org_id = {org_id:UInt64} AND ns_id = {ns_id:UInt64}",
    )
    assert [int(r["generation"]) for r in lists] == [1]

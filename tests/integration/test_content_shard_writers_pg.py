"""The shard writes of the ingest run and the bulk writes on a Postgres database and content
shards of the test's own (LOOM_PG_DSN, LOOM_CH_*)
(docs/architecture/content-writers.md#shard-writes): an ingest run's publish and a bulk
add's commit, each run once through main's Postgres path and once through its shard write,
leave on the shard the rows the cutover copies of main's result, table by table, sealed
columns opened; a multi-row call refuses a moved head by row and writes the rest, as main's
bulk commit does once it retries without it; a held namespace, an org at its documents
limit and an unfinished erasure of the namespace refuse as main does, nothing written, and
a user erasure waiting on a hold of the namespace holds back neither."""

from __future__ import annotations

import time
import uuid
from collections.abc import AsyncIterator, Mapping, Sequence
from dataclasses import replace
from datetime import UTC, datetime
from typing import Any

import numpy as np
import pytest

from loom_extractor import extract
from scripts.gates.testsupport.fault_gate import directory_cases
from server.core import ch, content_directory, org_quota, pg
from server.core.errors import ErasureUnfinished, LegalHoldError, QuotaExceededError
from server.embedding import get_embedder
from server.knowledge.app import (
    chunk_writes,
    content_cutover,
    content_documents,
    content_ingest,
    content_quotas,
    embed_drain,
    ingest_run,
)
from server.knowledge.app.content_documents import Text
from server.knowledge.app.ingest_run import Parsed, render_text
from server.knowledge.app.legal_holds import hold_row
from server.knowledge.domain import content_seal
from server.knowledge.domain.chunking import Chunk
from server.knowledge.domain.content_seal import DIRECT
from server.knowledge.domain.document_gate import NO_NEW_TEXT, DocumentAdmission
from server.knowledge.domain.extract import parse_artifact, structural
from server.knowledge.domain.legal_holds import PRESERVED, Hold, Target
from server.knowledge.domain.sources import source_tag
from server.knowledge.store import blobs, shard_segments, source_keys
from server.knowledge.store import chunks as chunks_repo
from server.knowledge.store import documents as documents_repo
from server.knowledge.store import legal_holds as holds_store
from server.knowledge.store.documents import build_document_row
from server.knowledge.store.pg_documents import HeadMoved
from server.settings import settings
from tests.integration._content_shards import Shards, writer_shards
from tests.integration._resources import unique_org
from tests.unit.embedder_tokens import window_spec

pytestmark = pytest.mark.asyncio

NS = "docs"
URI = "doc://kb/guide"
OTHER = "doc://kb/notes"
PAGE = (
    b"<html><body><h1>Guide</h1><p>Visible one.</p>"
    b'<p style="display:none">Hidden words.</p><p>Visible two.</p></body></html>'
)
AUTHOR = {
    "agent": "importer",
    "user_id": "ana",
    "session_id": "s-1",
    "actor": "user:ana",
    "source_class": "imported",
}
# Columns that name the org, the namespace or the writer's batch rather than the document:
# a shard write's content version is its batch's, the cutover's main's version.
_PLACED = {"org_id", "ns_id", "org", "namespace", "ins_time", "created_at", "content_version"}
_BATCH = {"head_version", "writer_bucket", "access_group", "key_no", "wrapped_key", "enc"}


@pytest.fixture
async def shards(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Shards]:
    async with writer_shards(monkeypatch) as found:
        monkeypatch.setattr(settings, "content_writer_batch_seconds", 0.05)
        content_quotas._orgs.clear()
        org_quota.reset()
        try:
            yield found
        finally:
            content_quotas._orgs.clear()
            org_quota.reset()


def _vector(seed: int, dim: int) -> list[float]:
    rng = np.random.default_rng(seed)
    return [float(x) for x in rng.standard_normal(dim)]


def _admitted(*rows: Mapping[str, Any]) -> DocumentAdmission:
    """The suites' admission of `rows`' texts, as a run reads it before its publish."""
    org, namespace = str(rows[0]["org"]), str(rows[0]["namespace"])
    pairs = frozenset((str(r["source_uri"]), str(r["content_sha256"])) for r in rows)
    return DocumentAdmission(org, namespace, pairs)


def _parsed() -> Parsed:
    """A page extracted as the ingest run's extraction gives it, with a hidden block."""
    a = extract(PAGE, "page.html")
    artifact = parse_artifact(a.to_json(), fmt=a.format, max_bytes=1 << 24)
    return Parsed(
        artifact=artifact,
        rendered=render_text(artifact),
        chunks=structural.chunk_artifact(artifact, spec=window_spec(300, 0.83)),
        original_size=len(PAGE),
        admission=NO_NEW_TEXT,
        title="Guide",
        description="how to use the guide",
        metadata="{}",
        embedder=get_embedder(),
    )


async def _stored(org: str, parsed: Parsed) -> tuple[str, Parsed]:
    """The upload and the run's artifact stored in `org`'s namespace, as the upload and the
    run store them; the upload's sha and `parsed` naming its artifact."""
    upload = await blobs.put(org, NS, PAGE, uploader=AUTHOR["user_id"])
    artifact = await blobs.put(org, NS, parsed.artifact.to_json(), uploader=AUTHOR["user_id"])
    return upload, replace(parsed, artifact_sha256=artifact)


def _job(org: str, upload: str) -> dict[str, Any]:
    return {
        **AUTHOR,
        "org": org,
        "namespace": NS,
        "source_uri": URI,
        "tags": ["kb"],
        "metadata": "{}",
        "ingestion_id": str(uuid.uuid4()),
        "sha256": upload,
        "content_type": "text/html",
        "filename": "page.html",
    }


async def _main_ingest(org: str, parsed: Parsed, version: int) -> dict[str, Any]:
    """Main's publish of a run (`ingest_run._publish`): its chunks, then its document row;
    the row."""
    upload, parsed = await _stored(org, parsed)
    job, now = _job(org, upload), datetime.now(UTC).replace(tzinfo=None, microsecond=0)
    dim = parsed.embedder.dim
    vectors = [_vector(i, dim) for i in range(len(parsed.chunks))]
    rows = ingest_run._chunk_rows(
        job, parsed, vectors, version=version, revision=1, now=now, visible=[]
    )
    await chunk_writes.insert_chunks(rows)
    row = dict(
        ingest_run._document_row(job, parsed, prior=None, version=version, revision=1, now=now)
    )
    await documents_repo.insert_one(
        row, admission=_admitted(row), over=0, retire_older=True, chunked=True
    )
    return row


async def _shard_ingest(org: str, parsed: Parsed, row: Mapping[str, Any]) -> None:
    """The same run's publish in `org` through its shard write: main's row, under `org`."""
    await _stored(org, parsed)
    moved = {**row, "org": org}
    await content_ingest.publish(
        moved,
        over=0,
        admission=_admitted(moved),
        chunks=parsed.chunks,
        marks=ingest_run.chunk_marks(parsed, []),
    )


def _bulk_rows(org: str, version: int) -> list[dict[str, Any]]:
    return [
        dict(
            build_document_row(
                prior=None,
                org=org,
                namespace=NS,
                source_uri=uri,
                content=text,
                title=f"title of {uri}",
                revision=1,
                version=version + i,
                tags=["kb"],
                **AUTHOR,
            )
        )
        for i, (uri, text) in enumerate(((URI, "the zebra crossing plan"), (OTHER, "notes")))
    ]


def _cut(row: Mapping[str, Any]) -> Chunk:
    return Chunk(idx=0, text=str(row["content"]), context=f"context of {row['source_uri']}")


async def _main_bulk(org: str, version: int) -> list[dict[str, Any]]:
    """Main's bulk add (`writes._insert_bulk`): each entry's chunks, then the rows in one
    commit; the rows."""
    rows = _bulk_rows(org, version)
    embedder = get_embedder()
    now = datetime.now(UTC).replace(tzinfo=None, microsecond=0)
    for i, row in enumerate(rows):
        chunk = _cut(row)
        await chunk_writes.insert_chunks(
            chunks_repo.build_chunk_rows(
                org=org,
                namespace=NS,
                source_uri=str(row["source_uri"]),
                title=str(row["title"]),
                chunks=[chunk],
                contexts=[chunk.context],
                embeddings=[_vector(i, embedder.dim)],
                tags=["kb"],
                metadata="{}",
                doc_version=int(row["version"]),
                revision=1,
                doc_format="",
                embedding_model=embedder.model_name,
                embedding_dim=embedder.dim,
                now=now,
                author=AUTHOR,
            )
        )
    await documents_repo.insert_many(
        rows,
        admission=_admitted(*rows),
        over={str(r["source_uri"]): 0 for r in rows},
        retire_older={str(r["source_uri"]) for r in rows},
        chunked=True,
    )
    return rows


async def _shard_bulk(org: str, rows: Sequence[Mapping[str, Any]]) -> None:
    moved = [{**r, "org": org} for r in rows]
    refused = await content_documents.insert_many(
        moved,
        admission=_admitted(*moved),
        over={str(r["source_uri"]): 0 for r in moved},
        texts={str(r["source_uri"]): Text(chunks=[_cut(r)]) for r in moved},
    )
    assert refused == {}


async def _entry(org: str) -> content_directory.Entry:
    return (await content_directory.resolve(org, [NS])).placed[NS]


async def _rows(entry: content_directory.Entry, sql: str) -> list[dict[str, Any]]:
    [shard] = entry.shard_ids()
    c = await content_directory.writer_client(shard)
    return await c.query_all(sql, {"org_id": entry.org_id, "ns_id": entry.ns_id})


def _document(row: Mapping[str, Any], left_out: set[str] = _PLACED) -> dict[str, Any]:
    return {k: v for k, v in row.items() if k not in left_out}


_IN_NAMESPACE = "WHERE org_id = {org_id:UInt64} AND ns_id = {ns_id:UInt64}"


async def _tables(entry: content_directory.Entry) -> dict[str, list[Any]]:
    """What the namespace's shard holds of its documents, by table: each head's plain
    columns with its sealed metadata and segments opened, the segments' plain columns, the
    vectors' keys and marks, and each original's part opened under the namespace's
    source-0 sealing subkey."""
    heads = await _rows(
        entry, f"SELECT * FROM heads FINAL {_IN_NAMESPACE} ORDER BY doc_key, content_version"
    )
    at = {str(h["source_uri"]): (int(h["content_version"]), False) for h in heads}
    opened = await shard_segments.versions_at(entry.org, entry.namespace, at, sealed=True)
    segments = await _rows(
        entry,
        "SELECT * EXCEPT (enc) FROM segments "
        f"{_IN_NAMESPACE} ORDER BY doc_key, content_version, chunk",
    )
    vectors = await _rows(
        entry,
        "SELECT doc_key, content_version, chunk, model, hidden, hidden_passage FROM vectors "
        f"{_IN_NAMESPACE} ORDER BY doc_key, content_version, chunk, model",
    )
    originals = await _rows(
        entry,
        "SELECT * REPLACE (toString(sha256) AS sha256, hex(data) AS data) "
        f"FROM document_blobs FINAL {_IN_NAMESPACE} ORDER BY sha256, hold_no, part",
    )
    async with pg.transaction() as conn:
        [(_, source)] = (
            await source_keys.writer_keys(conn, entry.org, [(NS, DIRECT)], registered=True)
        ).values()
    _, sealing = content_seal.subkeys(source)
    for r in originals:
        place = content_seal.original_place(
            entry.org_id, entry.ns_id, str(r["sha256"]), int(r["hold_no"]), int(r["part"])
        )
        r["data"] = content_seal.open_original(bytes.fromhex(r["data"]), sealing, place)
        # The cutover knows an original's uploader alone (`loom.document_uploaders`).
        del r["agent"], r["session_id"]
    return {
        "heads": [
            (
                _document(h, _PLACED | _BATCH),
                opened[str(h["source_uri"])].sealed,
                opened[str(h["source_uri"])].segments,
            )
            for h in heads
        ],
        "segments": [_document(r) for r in segments],
        "vectors": [_document(r) for r in vectors],
        "document_blobs": [_document(r) for r in originals],
    }


@pytest.mark.parametrize("path", ["ingest", "bulk"])
async def test_a_shard_write_leaves_the_rows_the_cutover_copies_of_mains_write(
    shards: Shards, path: str
) -> None:
    """Fails on main, which has no shard write of an ingest run's publish or a bulk add."""
    main, shard = unique_org("sw-main"), unique_org("sw-shard")
    await directory_cases.place(shard, NS, shards.pooled[0])
    version = time.time_ns()
    if path == "ingest":
        parsed = _parsed()
        await _shard_ingest(shard, parsed, await _main_ingest(main, parsed, version))
    else:
        await _shard_bulk(shard, await _main_bulk(main, version))
    assert await content_cutover.cutover_org(main) == [NS]
    copied, written = await _entry(main), await _entry(shard)
    # The shard write queues its chunks to be embedded; the cutover copies main's vectors.
    await embed_drain.drain(list(written.shard_ids()))

    found, expected = await _tables(written), await _tables(copied)
    for table, rows in expected.items():
        assert found[table] == rows, table
    assert [h["state"] for h, _, _ in found["heads"]] == ["live"] * len(found["heads"])
    if path == "ingest":
        [(_, sealed, segments)] = found["heads"]
        assert sealed["blob_path"] and sealed["artifact_sha256"]
        assert any(s.hidden for s in segments)
        assert [r["data"] for r in found["document_blobs"]] != []


async def _main_rows(org: str) -> dict[str, tuple[int, bool]]:
    """Each of main's heads of the namespace: its version and whether it is deleted."""
    rows = await pg.fetch(
        "SELECT source_uri, version, deleted FROM loom.knowledge_heads "
        "WHERE org = $1 AND namespace = $2",
        org,
        NS,
    )
    return {str(r["source_uri"]): (int(r["version"]), bool(r["deleted"])) for r in rows}


async def _shard_heads(entry: content_directory.Entry) -> dict[str, tuple[int, str]]:
    """Each head of the namespace's shard: its content version and state."""
    rows = await _rows(
        entry,
        "SELECT source_uri, content_version, toString(state) AS state FROM heads FINAL "
        f"{_IN_NAMESPACE} AND state IN ('live', 'deleted') "
        "ORDER BY source_uri, content_version",
    )
    return {str(r["source_uri"]): (int(r["content_version"]), str(r["state"])) for r in rows}


def _row(org: str, uri: str, text: str, version: int, **fields: Any) -> dict[str, Any]:
    return dict(
        build_document_row(
            prior=None,
            org=org,
            namespace=NS,
            source_uri=uri,
            content=text,
            title=uri,
            revision=1,
            version=version,
            **{**AUTHOR, **fields},
        )
    )


def _tombstone(org: str, uri: str, **fields: Any) -> dict[str, Any]:
    now = datetime.now(UTC).replace(tzinfo=None)
    return _row(org, uri, "", time.time_ns(), superseded_at=now, **fields)


async def _main_write(rows: Sequence[dict[str, Any]], over: Mapping[str, int]) -> None:
    live = [r for r in rows if r["superseded_at"] is None]
    await documents_repo.insert_many(
        list(rows),
        admission=_admitted(*live) if live else NO_NEW_TEXT,
        over=over,
    )


async def _shard_write(
    rows: Sequence[dict[str, Any]], over: Mapping[str, int]
) -> dict[str, Exception]:
    live = [r for r in rows if r["superseded_at"] is None]
    return await content_documents.insert_many(
        rows,
        admission=_admitted(*live) if live else NO_NEW_TEXT,
        over=over,
        texts={str(r["source_uri"]): Text(chunks=[_cut(r)]) for r in live},
    )


async def _written(org: str, entry: content_directory.Entry | None, *uris: str) -> None:
    """`uris` written in `org`, on the shard of `entry` or, with none, on main."""
    rows = [_row(org, u, f"first text of {u}", time.time_ns()) for u in uris]
    if entry is None:
        await _main_write(rows, {u: 0 for u in uris})
    else:
        assert await _shard_write(rows, {u: 0 for u in uris}) == {}


async def test_a_moved_head_in_a_multi_row_call_is_answered_as_main_answers_it(
    shards: Shards,
) -> None:
    main, shard = unique_org("sw-moved-main"), unique_org("sw-moved-shard")
    entry = await directory_cases.place(shard, NS, shards.pooled[0])
    await _written(main, None, URI, OTHER)
    await _written(shard, entry, URI, OTHER)
    read_main, read_shard = await _main_rows(main), await _shard_heads(entry)
    # Another writer moves URI's head after both calls read it.
    await _main_write([_row(main, URI, "moved", time.time_ns())], {URI: read_main[URI][0]})
    moved = [_row(shard, URI, "moved", time.time_ns())]
    assert await _shard_write(moved, {URI: read_shard[URI][0]}) == {}
    before_main, before_shard = await _main_rows(main), await _shard_heads(entry)

    # Both refuse the whole call, naming the moved head and writing nothing; a bulk commit
    # takes that entry out and commits the rest again (`writes._commit_bulk_rows`).
    for org, write, read, before, rows_of in (
        (main, _main_write, read_main, before_main, lambda: _main_rows(main)),
        (shard, _shard_write, read_shard, before_shard, lambda: _shard_heads(entry)),
    ):
        rows = [_row(org, u, f"second text of {u}", time.time_ns()) for u in (URI, OTHER)]
        with pytest.raises(HeadMoved) as refused:
            await write(rows, {u: read[u][0] for u in (URI, OTHER)})
        assert refused.value.source_uri == URI
        assert await rows_of() == before
        await write(rows[1:], {OTHER: read[OTHER][0]})
        after = await rows_of()
        assert after[URI] == before[URI] and after[OTHER] != before[OTHER]


async def _hold(org: str, *targets: Target) -> None:
    now = datetime.now(UTC).replace(tzinfo=None)
    hold = Hold(
        org=org,
        namespace=NS,
        hold_no=1,
        state="active",
        reason="matter",
        targets=targets,
        placed_by="human:ann",
        placed_at=now,
        updated_by="human:ann",
        updated_at=now,
        released_by="",
        released_at=None,
        erased_at=None,
        version=time.time_ns(),
    )
    await holds_store.write(hold_row(hold))


async def test_a_held_namespaces_tombstones_are_refused_as_main_refuses_them(
    shards: Shards,
) -> None:
    main, shard = unique_org("sw-held-main"), unique_org("sw-held-shard")
    entry = await directory_cases.place(shard, NS, shards.pooled[0])
    tags = [source_tag("drive")]
    for org, at in ((main, None), (shard, entry)):
        rows = [_row(org, u, f"text of {u}", time.time_ns(), tags=tags) for u in (URI, OTHER)]
        if at is None:
            await _main_write(rows, {URI: 0, OTHER: 0})
        else:
            assert await _shard_write(rows, {URI: 0, OTHER: 0}) == {}
        await _hold(org, Target("source", "drive"))
    read_main, read_shard = await _main_rows(main), await _shard_heads(entry)

    with pytest.raises(LegalHoldError) as held:
        await _main_write(
            [_tombstone(main, u, tags=tags) for u in (URI, OTHER)],
            {u: read_main[u][0] for u in (URI, OTHER)},
        )
    refused = await _shard_write(
        [_tombstone(shard, u, tags=tags) for u in (URI, OTHER)],
        {u: read_shard[u][0] for u in (URI, OTHER)},
    )
    assert str(held.value) == PRESERVED["delete"] and held.value.status_code == 423
    assert sorted(refused) == sorted([URI, OTHER])
    for e in refused.values():
        assert isinstance(e, LegalHoldError)
        assert (str(e), e.status_code) == (str(held.value), held.value.status_code)
    assert await _main_rows(main) == read_main
    assert await _shard_heads(entry) == read_shard


async def test_an_org_at_its_documents_limit_is_refused_as_main_refuses_it(
    shards: Shards,
) -> None:
    main, shard = unique_org("sw-quota-main"), unique_org("sw-quota-shard")
    entry = await directory_cases.place(shard, NS, shards.pooled[0])
    # Main holds a counted org to its limit (`usage_counts`); the shards count their own.
    await pg.execute(
        "INSERT INTO loom.org_usage_counts (org, unit, shard, n, counted_at) "
        "VALUES ($1, $2, 0, 0, now())",
        main,
        org_quota.DOCUMENTS,
    )
    for org in (main, shard):
        org_quota.set_limit(org, org_quota.DOCUMENTS, 1)
    await _written(main, None, URI)
    await _written(shard, entry, URI)
    read_main, read_shard = await _main_rows(main), await _shard_heads(entry)

    with pytest.raises(QuotaExceededError) as main_refused:
        await _main_write([_row(main, OTHER, "one too many", time.time_ns())], {OTHER: 0})
    with pytest.raises(QuotaExceededError) as shard_refused:
        row = _row(shard, OTHER, "one too many", time.time_ns())
        await content_documents.insert_one(
            row, admission=_admitted(row), over=0, text=Text(chunks=[_cut(row)])
        )
    same = ("unit", "limit", "adding")
    assert {k: shard_refused.value.extra[k] for k in same} == {
        k: main_refused.value.extra[k] for k in same
    }
    assert shard_refused.value.status_code == main_refused.value.status_code == 409
    assert await _main_rows(main) == read_main
    assert await _shard_heads(entry) == read_shard


async def _erasure(org: str, scope_type: str, value: str) -> None:
    await pg.execute(
        "INSERT INTO loom.erasure_ledger (org, id, scope_type, scope_value, requested_at) "
        "VALUES ($1, $2, $3, $4, now())",
        org,
        uuid.uuid4(),
        scope_type,
        value,
    )


async def test_an_unfinished_erasure_of_the_namespace_refuses_as_on_main_and_a_users_wait_does_not(
    shards: Shards,
) -> None:
    main, shard = unique_org("sw-erasure-main"), unique_org("sw-erasure-shard")
    entry = await directory_cases.place(shard, NS, shards.pooled[0])
    await _written(main, None, URI)
    await _written(shard, entry, URI)
    # A user's erasure waits on a hold of URI: neither holds back another document's write.
    for org in (main, shard):
        await _hold(org, Target("document", URI))
        await _erasure(org, "user_id", "bo")
        await ch.get_client().insert(
            "erasure_hold_waits",
            [
                {
                    "org": org,
                    "namespace": NS,
                    "erasure_id": uuid.uuid4(),
                    "source_uri": URI,
                    "user_id": "bo",
                    "scope_type": "user_id",
                    "hold_ids": [1],
                    "state": "waiting",
                    "version": time.time_ns(),
                }
            ],
        )
    await _written(main, None, OTHER)
    await _written(shard, entry, OTHER)
    read_main, read_shard = await _main_rows(main), await _shard_heads(entry)

    for org in (main, shard):
        await _erasure(org, "namespace", NS)
    late = "doc://kb/late"
    with pytest.raises(ErasureUnfinished) as main_waits:
        await _main_write([_row(main, late, "late text", time.time_ns())], {late: 0})
    with pytest.raises(ErasureUnfinished) as shard_waits:
        await _shard_write([_row(shard, late, "late text", time.time_ns())], {late: 0})
    assert str(shard_waits.value) == str(main_waits.value)
    assert await _main_rows(main) == read_main
    assert await _shard_heads(entry) == read_shard

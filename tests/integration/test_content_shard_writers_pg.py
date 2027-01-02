"""The shard writes on a Postgres database and content shards of the test's own (LOOM_PG_DSN,
LOOM_CH_*) (docs/architecture/content-writers.md#shard-writes).

Each write runs once through main's Postgres path and once through its shard write: an
ingest run's publish, a bulk add, a bulk delete, a recheck, a move and a restore leave on
the shard the rows the cutover copies of main's result, table by table, sealed columns
opened, and a sync state the members it copies of main's. Each refusal is main's, with
nothing written. A call at the documents limit that deletes as many documents as it adds
is written whole, whatever its order or writer buckets. A user erasure waiting on a hold of
the namespace holds back none."""

from __future__ import annotations

import asyncio
import json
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
from server.core import (
    ch,
    content_directory,
    governance_journal,
    naming,
    org_quota,
    pg,
    pg_cursors,
)
from server.core.errors import ErasureUnfinished, LegalHoldError, QuotaExceededError
from server.embedding import get_embedder
from server.knowledge.app import (
    chunk_writes,
    content_cutover,
    content_documents,
    content_ingest,
    content_quotas,
    content_writer,
    embed_drain,
    ingest_run,
    move,
    restore,
)
from server.knowledge.app.content_documents import Text
from server.knowledge.app.ingest_run import Parsed, render_text
from server.knowledge.app.legal_holds import hold_row
from server.knowledge.domain import access_list, content_seal
from server.knowledge.domain.access_list import AccessList
from server.knowledge.domain.chunking import Chunk
from server.knowledge.domain.content_seal import DIRECT, doc_address
from server.knowledge.domain.document_gate import NO_NEW_TEXT, DocumentAdmission
from server.knowledge.domain.extract import parse_artifact, structural
from server.knowledge.domain.legal_holds import PRESERVED, Hold, Target
from server.knowledge.domain.sources import SYNC_STATE_CONSUMER, source_tag
from server.knowledge.store import access_groups as group_store
from server.knowledge.store import blobs, shard_segments, shard_sync, source_keys
from server.knowledge.store import chunks as chunks_repo
from server.knowledge.store import documents as documents_repo
from server.knowledge.store import legal_holds as holds_store
from server.knowledge.store import restore as restore_repo
from server.knowledge.store.documents import DocumentRow, build_document_row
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
# The same text with nothing hidden: the page as an extraction that found no hidden text
# read it, which a hidden-text recheck then reads again.
PLAIN = PAGE.replace(b' style="display:none"', b"")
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
# A superseded version's text: main keeps only its chunks, which the cutover copies as its
# segments and hashes with the head's title (`content_cutover._head`), where a shard keeps
# the version as it was written. Its hash, segments, vectors and originals are left out.
_DERIVED = {"content_sha256"}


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


def _parsed(page: bytes = PAGE) -> Parsed:
    """A page extracted as the ingest run's extraction gives it, by default with a hidden
    block."""
    a = extract(page, "page.html")
    artifact = parse_artifact(a.to_json(), fmt=a.format, max_bytes=1 << 24)
    return Parsed(
        artifact=artifact,
        rendered=render_text(artifact),
        chunks=structural.chunk_artifact(artifact, spec=window_spec(300, 0.83)),
        original_size=len(page),
        admission=NO_NEW_TEXT,
        title="Guide",
        description="how to use the guide",
        metadata="{}",
        embedder=get_embedder(),
    )


async def _stored(org: str, parsed: Parsed, page: bytes = PAGE) -> tuple[str, Parsed]:
    """The upload and the run's artifact stored in `org`'s namespace, as the upload and the
    run store them; the upload's sha and `parsed` naming its artifact."""
    upload = await blobs.put(org, NS, page, uploader=AUTHOR["user_id"])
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


async def _main_ingest(
    org: str, parsed: Parsed, version: int, page: bytes = PAGE
) -> dict[str, Any]:
    """Main's publish of a run (`ingest_run._publish`): its chunks, then its document row;
    the row."""
    upload, parsed = await _stored(org, parsed, page)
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


async def _shard_ingest(
    org: str, parsed: Parsed, row: Mapping[str, Any], page: bytes = PAGE, over: int = 0
) -> None:
    """The same run's publish in `org` through its shard write, over the version `over` it
    read: main's row, under `org`."""
    await _stored(org, parsed, page)
    moved = {**row, "org": org}
    await content_ingest.publish(
        moved,
        over=over,
        admission=_admitted(moved),
        chunks=parsed.chunks,
        marks=ingest_run.chunk_marks(parsed, []),
    )


async def _main_recheck(org: str, live: Mapping[str, Any], parsed: Parsed) -> dict[str, Any]:
    """Main's publish of a hidden-text recheck that found the page's hidden block
    (`ingest_run._publish_recheck`): the live version's chunks copied with their new marks,
    then the recheck's row over the live one; the row."""
    _, parsed = await _stored(org, parsed)
    head = await documents_repo.get_one(org, NS, URI)
    assert head is not None and head.version == live["version"]
    job = _job(org, str(live["blob_path"]))
    r = ingest_run._Recheck(
        head, parsed.rendered, True, parsed.artifact, parsed.artifact_sha256 or ""
    )
    version = documents_repo.version_past(head.version)
    _, rechunked, _, _ = await ingest_run._rechunk_or_reflag(job, r, version)
    assert rechunked
    row = dict(ingest_run._recheck_row(job, r, head, version))
    await documents_repo.insert_one(
        row, admission=_admitted(row), over=head.version, retire_older=True, chunked=True
    )
    return row


def _bulk_rows(org: str, version: int, namespace: str = NS) -> list[dict[str, Any]]:
    return [
        dict(
            build_document_row(
                prior=None,
                org=org,
                namespace=namespace,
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


async def _main_bulk(org: str, version: int, namespace: str = NS) -> list[dict[str, Any]]:
    """Main's bulk add (`writes._insert_bulk`): each entry's chunks, then the rows in one
    commit; the rows."""
    rows = _bulk_rows(org, version, namespace)
    embedder = get_embedder()
    now = datetime.now(UTC).replace(tzinfo=None, microsecond=0)
    for i, row in enumerate(rows):
        chunk = _cut(row)
        await chunk_writes.insert_chunks(
            chunks_repo.build_chunk_rows(
                org=org,
                namespace=namespace,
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


async def _main_bulk_delete(
    org: str, version: int
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Main's bulk add, then its bulk delete (`writes._delete_bulk`): a tombstone of each
    live row in one commit; the rows added and the tombstones."""
    added = await _main_bulk(org, version)
    now = datetime.now(UTC).replace(tzinfo=None)
    live = [await documents_repo.get_one(org, NS, u) for u in (URI, OTHER)]
    rows = [
        dict(
            build_document_row(d, version=documents_repo.version_past(d.version), superseded_at=now)
        )
        for d in live
        if d is not None
    ]
    async with _removal(org) as records:
        await documents_repo.insert_many(
            rows,
            admission=NO_NEW_TEXT,
            over={d.source_uri: d.version for d in live if d is not None},
            retire_older={URI, OTHER},
        )
    assert await _recorded(records)
    return added, rows


def _removal(org: str) -> Any:
    """A bulk delete's removal (`writes._removal`), whose records its store write writes."""
    return governance_journal.removal(
        "knowledge.bulk_delete",
        org=org,
        namespace=NS,
        body={"addresses": [URI, OTHER]},
        actor=AUTHOR["actor"],
        at_store_write=True,
    )


async def _recorded(records: Sequence[str]) -> bool:
    found = await pg.fetchval(
        "SELECT count(*) FROM loom.governance_outbox WHERE record_id::text = ANY($1::text[])",
        list(records),
    )
    return bool(records) and found == len(records)


async def _shard_bulk(org: str, rows: Sequence[Mapping[str, Any]]) -> None:
    moved = [{**r, "org": org} for r in rows]
    refused = await content_documents.insert_many(
        moved,
        admission=_admitted(*moved),
        over={str(r["source_uri"]): 0 for r in moved},
        texts={str(r["source_uri"]): Text(chunks=[_cut(r)]) for r in moved},
    )
    assert refused == {}


async def _entry(org: str, namespace: str = NS) -> content_directory.Entry:
    return (await content_directory.resolve(org, [namespace])).placed[namespace]


async def _rows(entry: content_directory.Entry, sql: str) -> list[dict[str, Any]]:
    [shard] = entry.shard_ids()
    c = await content_directory.writer_client(shard)
    return await c.query_all(sql, {"org_id": entry.org_id, "ns_id": entry.ns_id})


def _document(row: Mapping[str, Any], left_out: set[str] = _PLACED) -> dict[str, Any]:
    return {k: v for k, v in row.items() if k not in left_out}


_IN_NAMESPACE = "WHERE org_id = {org_id:UInt64} AND ns_id = {ns_id:UInt64}"


async def _tables(entry: content_directory.Entry) -> dict[str, list[Any]]:
    """What the namespace's shard holds of its documents, by table: each head's plain
    columns and its access group's list and members, each document's served version's
    sealed metadata and segments opened, the served versions' segments' plain columns and
    vectors' keys and marks, and each part of an original a served version names, opened
    under the namespace's source-0 sealing subkey."""
    heads = await _rows(
        entry, f"SELECT * FROM heads FINAL {_IN_NAMESPACE} ORDER BY doc_key, content_version"
    )
    groups = await _groups(entry, {bytes(h["access_group"]) for h in heads})
    served = {str(h["source_uri"]): h for h in heads if h["state"] != "superseded"}
    at = {uri: (int(h["content_version"]), False) for uri, h in served.items()}
    opened = await shard_segments.versions_at(entry.org, entry.namespace, at, sealed=True)
    versions = {(bytes(h["doc_key"]), int(h["content_version"])) for h in served.values()}
    named = {
        str(v.sealed.get(c) or "")
        for v in opened.values()
        for c in ("blob_path", "artifact_sha256")
    }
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
            await source_keys.writer_keys(
                conn, entry.org, [(entry.namespace, DIRECT)], registered=True
            )
        ).values()
    _, sealing = content_seal.subkeys(source)
    for r in originals:
        place = content_seal.original_place(
            entry.org_id, entry.ns_id, str(r["sha256"]), int(r["hold_no"]), int(r["part"])
        )
        r["data"] = content_seal.open_original(bytes.fromhex(r["data"]), sealing, place)
        # The cutover knows an original's uploader alone (`loom.document_uploaders`).
        del r["agent"], r["session_id"]

    def of_served(r: Mapping[str, Any]) -> bool:
        return (bytes(r["doc_key"]), int(r["content_version"])) in versions

    return {
        "heads": [
            {
                **_document(
                    h, _PLACED | _BATCH | (_DERIVED if h["state"] == "superseded" else set())
                ),
                # When its deleting head landed, by the writer's clock or main's: whether
                # one did.
                "deleted_at": h["deleted_at"].year > 1970,
                "group": groups[bytes(h["access_group"])],
            }
            for h in heads
        ],
        "served": [(opened[u].sealed, opened[u].segments) for u in sorted(served)],
        "segments": [_document(r) for r in segments if of_served(r)],
        "vectors": [_document(r) for r in vectors if of_served(r)],
        "document_blobs": [_document(r) for r in originals if r["sha256"] in named],
    }


async def _groups(entry: content_directory.Entry, ids: set[bytes]) -> dict[bytes, Any]:
    """Each of the access groups `ids` as its list and members, which name no namespace
    where its id does. A group the shard does not hold, group 0 among them, is its id."""
    [shard] = entry.shard_ids()
    client = await content_directory.writer_client(shard)
    stored = await group_store.stored_groups(client, entry.org_id, entry.ns_id, ids)
    found: dict[bytes, Any] = {}
    for gid in ids:
        g = stored.get(gid)
        found[gid] = gid if g is None else (g.access_json, g.namespace_wide, sorted(g.members))
    return found


@pytest.mark.parametrize("path", ["ingest", "recheck", "bulk", "bulk_delete"])
async def test_a_shard_write_leaves_the_rows_the_cutover_copies_of_mains_write(
    shards: Shards, monkeypatch: pytest.MonkeyPatch, path: str
) -> None:
    """Fails on main, which has no shard write of an ingest run's publish, a recheck's, a
    bulk add or a bulk delete."""
    main, shard = unique_org("sw-main"), unique_org("sw-shard")
    placed = await directory_cases.place(shard, NS, shards.pooled[0])
    version = time.time_ns()
    if path == "ingest":
        parsed = _parsed()
        await _shard_ingest(shard, parsed, await _main_ingest(main, parsed, version))
    elif path == "recheck":
        # The recheck's run has no job row to save its stage in.
        async def saved(job: dict[str, Any], version: int, over: int) -> dict[str, Any]:
            return job

        monkeypatch.setattr(ingest_run, "_save_version", saved)
        plain, hidden = _parsed(PLAIN), _parsed()
        live = await _main_ingest(main, plain, version, PLAIN)
        await _shard_ingest(shard, plain, live, PLAIN)
        await embed_drain.drain(list(placed.shard_ids()))
        rechecked = await _main_recheck(main, live, hidden)
        [(over, _)] = (await _shard_heads(placed)).values()
        await _stored(shard, hidden)
        moved = {**rechecked, "org": shard}
        await content_ingest.recheck(
            moved, over=over, admission=_admitted(moved), spans=hidden.rendered.spans, visible=()
        )
    elif path == "bulk":
        await _shard_bulk(shard, await _main_bulk(main, version))
    else:
        added, tombstones = await _main_bulk_delete(main, version)
        await _shard_bulk(shard, added)
        # Main's chunks carried their vectors before the delete.
        await embed_drain.drain(list(placed.shard_ids()))
        heads = await _shard_heads(placed)
        async with _removal(shard) as records:
            refused = await content_documents.insert_many(
                [{**t, "org": shard} for t in tombstones],
                admission=NO_NEW_TEXT,
                over={u: heads[u][0] for u in (URI, OTHER)},
            )
        assert refused == {}
        assert await _recorded(records)
    assert await content_cutover.cutover_org(main) == [NS]
    copied, written = await _entry(main), await _entry(shard)
    # The shard write queues its chunks to be embedded; the cutover copies main's vectors.
    await embed_drain.drain(list(written.shard_ids()))

    found, expected = await _tables(written), await _tables(copied)
    for table, rows in expected.items():
        assert found[table] == rows, table
    states = {
        "ingest": ["live"],
        "recheck": ["superseded", "live"],
        "bulk": ["live", "live"],
        "bulk_delete": ["deleted", "deleted"],
    }
    assert [h["state"] for h in found["heads"]] == states[path]
    if path in ("ingest", "recheck"):
        [(sealed, segments)] = found["served"]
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


@pytest.mark.parametrize(
    "target", [Target("source", "drive"), Target("document", URI)], ids=["all", "one"]
)
async def test_a_call_with_held_tombstones_is_refused_whole_as_main_refuses_it(
    shards: Shards, target: Target
) -> None:
    """With a document target, the call's other tombstone is held by nothing: main refuses
    the whole call all the same (`documents._refuse_held`), and so does the shard write."""
    main, shard = unique_org("sw-held-main"), unique_org("sw-held-shard")
    entry = await directory_cases.place(shard, NS, shards.pooled[0])
    tags = [source_tag("drive")]
    for org, at in ((main, None), (shard, entry)):
        rows = [_row(org, u, f"text of {u}", time.time_ns(), tags=tags) for u in (URI, OTHER)]
        if at is None:
            await _main_write(rows, {URI: 0, OTHER: 0})
        else:
            assert await _shard_write(rows, {URI: 0, OTHER: 0}) == {}
        await _hold(org, target)
    read_main, read_shard = await _main_rows(main), await _shard_heads(entry)

    with pytest.raises(LegalHoldError) as main_refused:
        await _main_write(
            [_tombstone(main, u, tags=tags) for u in (URI, OTHER)],
            {u: read_main[u][0] for u in (URI, OTHER)},
        )
    with pytest.raises(LegalHoldError) as shard_refused:
        await _shard_write(
            [_tombstone(shard, u, tags=tags) for u in (URI, OTHER)],
            {u: read_shard[u][0] for u in (URI, OTHER)},
        )
    held = main_refused.value
    assert str(held) == PRESERVED["delete"] and held.status_code == 423
    assert held.extra["held"] == ([URI, OTHER] if target.kind == "source" else [URI])
    assert (str(shard_refused.value), shard_refused.value.status_code) == (str(held), 423)
    assert shard_refused.value.extra == held.extra
    assert await _main_rows(main) == read_main
    assert await _shard_heads(entry) == read_shard


async def _limited(shards: Shards, limit: int) -> tuple[str, str, content_directory.Entry]:
    """An org for main's write and one for the shard write, each held to `limit` documents,
    and the shard org's placed namespace."""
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
        org_quota.set_limit(org, org_quota.DOCUMENTS, limit)
    return main, shard, entry


@pytest.mark.parametrize("adding", [1, 2])
async def test_a_call_past_the_orgs_documents_limit_is_refused_whole_as_main_refuses_it(
    shards: Shards, adding: int
) -> None:
    """The org holds one document, with `adding` new ones in the call and one fewer left:
    with two, main's commit refuses both, not the second alone."""
    main, shard, entry = await _limited(shards, adding)
    await _written(main, None, URI)
    await _written(shard, entry, URI)
    read_main, read_shard = await _main_rows(main), await _shard_heads(entry)
    new = [f"doc://kb/new-{i}" for i in range(adding)]

    with pytest.raises(QuotaExceededError) as main_refused:
        await _main_write([_row(main, u, "one too many", time.time_ns()) for u in new], {})
    with pytest.raises(QuotaExceededError) as shard_refused:
        await _shard_write([_row(shard, u, "one too many", time.time_ns()) for u in new], {})
    same = ("unit", "limit", "adding")
    assert {k: shard_refused.value.extra[k] for k in same} == {
        k: main_refused.value.extra[k] for k in same
    }
    assert main_refused.value.extra["adding"] == adding
    assert shard_refused.value.status_code == main_refused.value.status_code == 409
    assert await _main_rows(main) == read_main
    assert await _shard_heads(entry) == read_shard


def _elsewhere(entry: content_directory.Entry, uri: str) -> str:
    """A new address in another writer bucket of `entry` than `uri`'s."""

    def bucket(u: str) -> int:
        return content_directory.doc_bucket(doc_address(u), entry.writer_buckets)

    i = 0
    while bucket(f"doc://kb/new-{i}") == bucket(uri):
        i += 1
    return f"doc://kb/new-{i}"


@pytest.mark.parametrize("buckets", [1, 2])
async def test_a_call_at_the_orgs_documents_limit_that_adds_one_then_deletes_one_is_written_whole(
    shards: Shards, buckets: int
) -> None:
    """The org holds two documents, its limit, and the call adds a third before it deletes
    one: main writes both rows, and so does the shard write. With one writer bucket its
    writer counts the deletion before the addition; with two the addition is in the other
    bucket, and carries the deletion as `retiring`. Fails without it, the addition refused
    alone."""
    main, shard, entry = await _limited(shards, 2)
    if buckets > 1:
        entry = await content_writer.change_buckets(shard, NS, buckets)
    await _written(main, None, URI, OTHER)
    await _written(shard, entry, URI, OTHER)
    read_main, read_shard = await _main_rows(main), await _shard_heads(entry)
    new = _elsewhere(entry, URI) if buckets > 1 else "doc://kb/new-0"

    await _main_write(
        [_row(main, new, "one more", time.time_ns()), _tombstone(main, URI)],
        {URI: read_main[URI][0]},
    )
    refused = await _shard_write(
        [_row(shard, new, "one more", time.time_ns()), _tombstone(shard, URI)],
        {URI: read_shard[URI][0]},
    )
    assert refused == {}
    on_main = {u: deleted for u, (_, deleted) in (await _main_rows(main)).items()}
    on_shard = {u: state for u, (_, state) in (await _shard_heads(entry)).items()}
    assert on_main == {URI: True, OTHER: False, new: False}
    assert on_shard == {URI: "deleted", OTHER: "live", new: "live"}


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


ARCHIVE = "archive"


def _admits(org: str, namespace: str, doc: DocumentRow) -> DocumentAdmission:
    """The suites' admission of `doc`'s text in `namespace`, as a move or a restore reads
    it."""
    return DocumentAdmission(org, namespace, frozenset({(doc.source_uri, doc.content_sha256)}))


async def _main_doc(org: str, namespace: str = NS, uri: str = URI) -> DocumentRow:
    doc = await documents_repo.get_one(org, namespace, uri, include_superseded=True)
    assert doc is not None
    return doc


async def _main_move(org: str) -> tuple[dict[str, Any], dict[str, Any]]:
    """Main's move of URI from NS to ARCHIVE (`move._move`): its originals stored there, its
    copy, then its source's tombstone; the copy's row and the columns it cleared."""
    doc = await _main_doc(org)
    started, arrived = await blobs.ch_now_s(), await move._arrived_s(doc)
    cleared = await move._store_originals(doc, ARCHIVE)
    copied = await move._copy(
        doc, ARCHIVE, None, cleared, _admits(org, ARCHIVE, doc), arrived=arrived, started=started
    )
    assert await move._delete_source(doc)
    return dict(copied.row), cleared


async def _shard_move(
    org: str, source: Mapping[str, Any], copied: Mapping[str, Any]
) -> content_documents.Originals:
    """The same move in `org` through its shard writes: the source's originals read off its
    shard, the copy of main's copy row under `org`, then the source's tombstone; the
    originals read."""
    entry = await _entry(org)
    [(version, _)] = (await _shard_heads(entry)).values()
    originals = await content_documents.source_originals({**source, "org": org})
    row = {**copied, **originals.cleared, "org": org}
    await content_documents.copy(
        row,
        admission=_admitted(row),
        over=0,
        source=NS,
        source_over=version,
        originals=originals.data,
    )
    await content_documents.insert_one(_tombstone(org, URI), admission=NO_NEW_TEXT, over=version)
    return originals


async def test_a_moves_shard_writes_leave_the_rows_the_cutover_copies_of_mains_move(
    shards: Shards,
) -> None:
    """Fails on main, which has no shard write of a move's copy."""
    main, shard = unique_org("sw-move-main"), unique_org("sw-move-shard")
    await directory_cases.place(shard, NS, shards.pooled[0])
    await directory_cases.place(shard, ARCHIVE, shards.pooled[0])
    parsed = _parsed()
    row = await _main_ingest(main, parsed, time.time_ns())
    await _shard_ingest(shard, parsed, row)
    copied, cleared = await _main_move(main)
    originals = await _shard_move(shard, row, copied)
    assert dict(originals.cleared) == cleared == {}
    assert sorted(await content_cutover.cutover_org(main)) == sorted([ARCHIVE, NS])
    written = await _entry(shard, ARCHIVE)
    await embed_drain.drain(list(written.shard_ids()))

    found, expected = await _tables(written), await _tables(await _entry(main, ARCHIVE))
    for table, rows in expected.items():
        assert found[table] == rows, table
    [head], [(sealed, segments)] = found["heads"], found["served"]
    assert head["state"] == "live" and sealed["blob_path"] and sealed["artifact_sha256"]
    assert any(s.hidden for s in segments) and found["document_blobs"] != []
    # The source's head is deleted on both.
    for org in (main, shard):
        [(_, state)] = (await _shard_heads(await _entry(org))).values()
        assert state == "deleted"


async def _main_delete(org: str) -> DocumentRow:
    """Main's delete of URI (`knowledge.delete`): its tombstone, whose publication retires
    its chunks at the tombstone's time; the tombstone."""
    doc = await _main_doc(org)
    tombstone = documents_repo.build_document_row(
        doc,
        version=documents_repo.version_past(doc.version),
        superseded_at=datetime.now(UTC).replace(tzinfo=None, microsecond=0),
    )
    await documents_repo.insert_one(
        tombstone, admission=NO_NEW_TEXT, over=doc.version, retire_older=True
    )
    return await _main_doc(org)


async def _main_restore(org: str, deleted: DocumentRow) -> None:
    """Main's restore of the deleted URI (`restore._write_back`): the chunks its delete
    retired brought back, then its row written back over the tombstone."""
    at = deleted.superseded_at
    assert at is not None
    versions = await restore_repo.retired_by_delete(org, NS, URI, deleted.revision, at)
    call = restore._Call(asyncio.Event())
    answer = await restore._write_back(
        deleted, versions, versions, at, call, _admits(org, NS, deleted)
    )
    assert answer.restored


async def _shard_delete(entry: content_directory.Entry) -> int:
    """URI's tombstone through its shard write; the version it deleted."""
    version = (await _shard_heads(entry))[URI][0]
    await content_documents.insert_one(
        _tombstone(entry.org, URI), admission=NO_NEW_TEXT, over=version
    )
    return version


async def _shard_restore(
    entry: content_directory.Entry, back: Mapping[str, Any], over: int
) -> None:
    row = {**back, "org": entry.org}
    await content_documents.restore(row, admission=_admitted(row), over=over)


async def test_a_restores_shard_write_leaves_the_rows_the_cutover_copies_of_mains_restore(
    shards: Shards,
) -> None:
    """Fails on main, which has no shard write of a restore's write-back."""
    main, shard = unique_org("sw-restore-main"), unique_org("sw-restore-shard")
    entry = await directory_cases.place(shard, NS, shards.pooled[0])
    await _shard_bulk(shard, await _main_bulk(main, time.time_ns()))
    await embed_drain.drain(list(entry.shard_ids()))
    await _main_restore(main, await _main_delete(main))
    # The row main wrote back, as the restore's write-back takes it.
    back = (await _main_doc(main)).model_dump()
    await _shard_restore(entry, back, await _shard_delete(entry))
    assert await content_cutover.cutover_org(main) == [NS]

    found, expected = await _tables(entry), await _tables(await _entry(main))
    for table, rows in expected.items():
        assert found[table] == rows, table
    assert [h["state"] for h in found["heads"]] == ["live", "live"]


async def test_a_sync_states_shard_write_leaves_the_members_the_cutover_copies_of_mains(
    shards: Shards,
) -> None:
    """A source's sync state written twice, the second without one of its members, once
    through main's `pg_cursors.put` and once through its shard write. Fails on main, which
    has no shard write of a sync state."""
    main, shard = unique_org("sw-sync-main"), unique_org("sw-sync-shard")
    await directory_cases.place(shard, NS, shards.pooled[0])
    source_id = str(uuid.uuid4())
    first = pg_cursors.Row(
        source_id=source_id,
        value="cursor-1",
        status="ok",
        members={"files": {"a": "one", "b": "two"}, "folders": {"f": "root"}},
    )
    second = replace(first, value="cursor-2", members={"files": {"a": "one", "b": "new"}})
    for row in (first, second):
        await pg_cursors.put(main, SYNC_STATE_CONSUMER, NS, "drive", row)
        await content_documents.put_sync(shard, SYNC_STATE_CONSUMER, NS, "drive", row)
    assert await content_cutover.cutover_org(main) == [NS]

    held = {
        org: await shard_sync.held_members(SYNC_STATE_CONSUMER, org, NS, "drive", source_id)
        for org in (main, shard)
    }
    assert held[shard] == held[main] == {("files", "a"): "one", ("files", "b"): "new"}
    heads = [
        await pg_cursors.get_many(SYNC_STATE_CONSUMER, [(org, NS, "drive", source_id)])
        for org in (main, shard)
    ]
    assert [(h.value, h.detail) for [h] in heads] == [("cursor-2", "")] * 2


@pytest.mark.parametrize("sync", ["mirror", "worker"])
async def test_a_syncs_rewrite_of_its_documents_leaves_the_rows_the_cutover_copies_of_mains(
    shards: Shards, sync: str
) -> None:
    """A mirror's new access lists in one call (`source_sync_mirror._rewrite_lists`) and a
    source worker's new metadata on its copy (`source_worker_turns`), each rewriting live
    heads over their text, once through the documents store and once through its shard
    write. Fails on main, which has no shard write of either."""
    main, shard = unique_org(f"sw-{sync}-main"), unique_org(f"sw-{sync}-shard")
    # An access list is stored only in a mirror.
    namespace = naming.new_mirror_name() if sync == "mirror" else NS
    entry = await directory_cases.place(shard, namespace, shards.pooled[0])
    await _shard_bulk(shard, await _main_bulk(main, time.time_ns(), namespace))
    await embed_drain.drain(list(entry.shard_ids()))
    uris = (URI, OTHER) if sync == "mirror" else (URI,)
    docs = [await _main_doc(main, namespace, u) for u in uris]
    if sync == "mirror":
        changed = {"access_json": access_list.to_json(AccessList(emails=("ana@example.com",)))}
    else:
        changed = {"metadata": json.dumps({"page": "2"}, sort_keys=True)}
    rows = [
        dict(build_document_row(d, version=documents_repo.version_past(d.version), **changed))
        for d in docs
    ]
    heads = await _shard_heads(entry)
    moved = [{**r, "org": shard} for r in rows]
    if sync == "mirror":
        over = {d.source_uri: d.version for d in docs}
        await documents_repo.insert_many(rows, admission=_admitted(*rows), over=over)
        over = {d.source_uri: heads[d.source_uri][0] for d in docs}
        refused = await content_documents.insert_many(moved, admission=_admitted(*moved), over=over)
        assert refused == {}
    else:
        [(doc, row, one)] = zip(docs, rows, moved, strict=True)
        await documents_repo.insert_one(row, admission=_admitted(row), over=doc.version)
        await content_documents.insert_one(one, admission=_admitted(one), over=heads[URI][0])
    assert await content_cutover.cutover_org(main) == [namespace]

    found, expected = await _tables(entry), await _tables(await _entry(main, namespace))
    for table, rows_of in expected.items():
        assert found[table] == rows_of, table
    assert [h["state"] for h in found["heads"]] == ["live", "live"]


async def _at_limit(main: str, shard: str) -> None:
    """Both orgs held to one document; main's counted (`usage_counts`), the shards' their
    own."""
    await pg.execute(
        "INSERT INTO loom.org_usage_counts (org, unit, shard, n, counted_at) "
        "VALUES ($1, $2, 0, 0, now())",
        main,
        org_quota.DOCUMENTS,
    )
    for org in (main, shard):
        org_quota.set_limit(org, org_quota.DOCUMENTS, 1)


async def test_a_moves_copy_at_the_documents_limit_is_admitted_and_a_restore_refused_as_on_main(
    shards: Shards,
) -> None:
    main, shard = unique_org("sw-move-quota-main"), unique_org("sw-move-quota-shard")
    entry = await directory_cases.place(shard, NS, shards.pooled[0])
    target = await directory_cases.place(shard, ARCHIVE, shards.pooled[0])
    await _at_limit(main, shard)
    await _written(main, None, URI)
    await _written(shard, entry, URI)
    source = (await _main_doc(main)).model_dump()

    # The copy adds a document the tombstone after it takes away: both admit it.
    copied, _ = await _main_move(main)
    await _shard_move(shard, source, copied)
    assert (await _main_doc(main, ARCHIVE)).superseded_at is None
    assert [state for _, state in (await _shard_heads(target)).values()] == ["live"]

    # A restore of the source adds one past the limit: both refuse it, writing nothing.
    with pytest.raises(QuotaExceededError) as main_refused:
        await _main_restore(main, await _main_doc(main))
    [(version, _)] = (await _shard_heads(entry)).values()
    with pytest.raises(QuotaExceededError) as shard_refused:
        await _shard_restore(entry, source, version)
    same = ("unit", "limit", "adding")
    assert {k: shard_refused.value.extra[k] for k in same} == {
        k: main_refused.value.extra[k] for k in same
    }
    assert (await _main_doc(main)).superseded_at is not None
    assert await _shard_heads(entry) == {URI: (version, "deleted")}


async def _main_copy(org: str, uri: str) -> None:
    """Main's copy of `uri` from NS to ARCHIVE (`move._copy`), with no originals."""
    doc = await _main_doc(org, uri=uri)
    started = await blobs.ch_now_s()
    admission = _admits(org, ARCHIVE, doc)
    await move._copy(doc, ARCHIVE, None, {}, admission, arrived=started, started=started)


async def _shard_copy(entry: content_directory.Entry, doc: DocumentRow) -> None:
    """The copy of `doc`, main's row of the same document, through its shard write."""
    copied = documents_repo.build_document_row(doc, namespace=ARCHIVE, version=1)
    row = {**copied, "org": entry.org}
    over = (await _shard_heads(entry))[doc.source_uri][0]
    await content_documents.copy(row, admission=_admitted(row), over=0, source=NS, source_over=over)


async def test_an_unfinished_erasure_refuses_a_copy_and_a_restore_as_on_main_and_a_users_wait_neither(
    shards: Shards,
) -> None:
    main, shard = unique_org("sw-move-erasure-main"), unique_org("sw-move-erasure-shard")
    entry = await directory_cases.place(shard, NS, shards.pooled[0])
    target = await directory_cases.place(shard, ARCHIVE, shards.pooled[0])
    held, late = "doc://kb/held", "doc://kb/late"
    await _written(main, None, URI, OTHER, late, held)
    await _written(shard, entry, URI, OTHER, late, held)
    await _main_restore(main, await _main_delete(main))
    back = (await _main_doc(main)).model_dump()
    await _shard_restore(entry, back, await _shard_delete(entry))
    deleted, version = await _main_delete(main), await _shard_delete(entry)

    # A user's erasure waits on a hold of another document: it holds back no copy.
    for org in (main, shard):
        await _hold(org, Target("document", held))
        await _erasure(org, "user_id", "bo")
        await ch.get_client().insert(
            "erasure_hold_waits",
            [
                {
                    "org": org,
                    "namespace": NS,
                    "erasure_id": uuid.uuid4(),
                    "source_uri": held,
                    "user_id": "bo",
                    "scope_type": "user_id",
                    "hold_ids": [1],
                    "state": "waiting",
                    "version": time.time_ns(),
                }
            ],
        )
    await _main_copy(main, OTHER)
    await _shard_copy(entry, await _main_doc(main, uri=OTHER))
    assert (await _main_doc(main, ARCHIVE, OTHER)).superseded_at is None
    assert [state for _, state in (await _shard_heads(target)).values()] == ["live"]

    # An unfinished erasure of each namespace: the restore where the document is and the
    # copy where it goes are both refused, writing nothing.
    for org in (main, shard):
        await _erasure(org, "namespace", NS)
        await _erasure(org, "namespace", ARCHIVE)
    read_shard, read_target = await _shard_heads(entry), await _shard_heads(target)
    with pytest.raises(ErasureUnfinished) as main_restore:
        await _main_restore(main, deleted)
    with pytest.raises(ErasureUnfinished) as shard_restore:
        await _shard_restore(entry, back, version)
    assert str(shard_restore.value) == str(main_restore.value)
    with pytest.raises(ErasureUnfinished) as main_copied:
        await _main_copy(main, late)
    with pytest.raises(ErasureUnfinished) as shard_copied:
        await _shard_copy(entry, await _main_doc(main, uri=late))
    assert str(shard_copied.value) == str(main_copied.value)
    assert await _shard_heads(entry) == read_shard
    assert await _shard_heads(target) == read_target
    assert await documents_repo.get_one(main, ARCHIVE, late, include_superseded=True) is None

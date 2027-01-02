"""A mirrored copy whose head records no chunks for its revision (one `loom authority
migrate` copied, one a reconcile moved onto ClickHouse's row, or one whose revision an older
build numbered) serves every live chunk of that revision to search, a parked page and the chunk read of an admitted copy
(`knowledge.outline`, `knowledge.synthesize`), as the ClickHouse authority serves a copy's
chunks. A chunk of another revision, written with the list that revision held, is never
served, nor is one of another version while the head records its chunks."""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from typing import Any

import pytest

from server.knowledge.app import parked_reads, source_documents, source_search
from server.knowledge.app import source_access as app
from server.knowledge.app.source_search_proofs import SearchProofs
from server.knowledge.domain.access_list import AccessList, to_json
from server.knowledge.domain.serving import Serving
from server.knowledge.store import source_candidates
from server.knowledge.store.documents import DocumentRow
from tests.unit.test_source_access_plan import MIRROR, URI
from tests.unit.test_source_access_plan import world as world  # the fixture

MODEL = "fake-model"
REVISION = 3
INGESTED = datetime(2025, 12, 1, tzinfo=UTC)
# The copy's text was written at version 10 of revision 3, and its list was refreshed
# since at version 11, which wrote no chunk. Revision 2 held other text under the list
# it held then.
SERVED = [(0, 10, REVISION), (1, 10, REVISION)]
OLDER_REVISION = (0, 8, REVISION - 1)
# What a head holds of its chunks: none recorded (a migrated head), or those of a revision
# before its own (an older build numbered the revision the head holds).
UNRECORDED = {
    "migrated": Serving(False, REVISION, None, None),
    "older": Serving(False, REVISION, REVISION - 1, 8),
}


def chunk(key: tuple[int, int, int]) -> dict[str, Any]:
    idx, version, revision = key
    return {
        "namespace": MIRROR,
        "source_uri": URI,
        "chunk_idx": idx,
        "doc_version": version,
        "revision": revision,
    }


def keys(items: list[Any]) -> list[tuple[int, int, int]]:
    return sorted(
        (int(c["chunk_idx"]), int(c["doc_version"]), int(c["revision"]))
        for c in (getattr(i, "candidate", i) for i in items)
    )


def _checked(item: Any) -> source_documents.CheckedDocument:
    """The copy `item` admitted, with its stored row at the head's version and revision."""
    row = DocumentRow(
        org="acme",
        namespace=MIRROR,
        source_uri=URI,
        doc_id="d",
        content="text",
        version=11,
        revision=REVISION,
        ingested_at=INGESTED,
    )
    return source_documents.CheckedDocument(item, row)


@pytest.fixture(params=["clickhouse", *(f"postgres-{k}" for k in UNRECORDED)])
def authority(request, world, monkeypatch) -> str:
    """The copy's stored row at revision 3, version 11, and its live chunks: each of
    `SERVED` and `OLDER_REVISION`. Under Postgres its head records no chunks."""
    world["doc"].update(revision=REVISION, version=11, ingested_at=INGESTED)
    if request.param != "clickhouse":
        monkeypatch.setattr(app.pg, "enabled", lambda: True)
        serving = UNRECORDED[request.param.removeprefix("postgres-")]
        world["heads"].side_effect = lambda *_a, **_k: {
            (MIRROR, URI): app.store.ReadHead(dict(world["doc"]), serving)
        }
    live = world["live"] = [chunk(k) for k in (*SERVED, OLDER_REVISION)]

    async def rows(_org, model, wanted, *, embedded_only=True):
        assert model == MODEL
        return [
            {**c, "content": f"text {c['chunk_idx']}@{c['doc_version']}", "context": "", "tags": []}
            for c in live
            if source_candidates.chunk_key(c) in set(wanted)
        ]

    async def live_keys(_org, model, wanted, *, embedded_only=True):
        return [source_candidates.chunk_key(r) for r in await rows(_org, model, wanted)]

    @asynccontextmanager
    async def stream(_org, namespace, source_uri, model) -> AsyncIterator[AsyncIterator[Any]]:
        assert (namespace, source_uri, model) == (MIRROR, URI, MODEL)

        async def each() -> AsyncIterator[dict[str, Any]]:
            for c in sorted(live, key=lambda c: (c["chunk_idx"], -c["doc_version"])):
                yield c

        yield each()

    monkeypatch.setattr(source_candidates, "chunks", rows)
    monkeypatch.setattr(source_candidates, "chunk_keys", live_keys)
    monkeypatch.setattr(source_documents.store, "chunk_candidates", stream)
    return str(request.param)


async def test_search_serves_every_chunk_of_the_revision_and_proves_them(world, authority):
    plan = await app.prepare("acme", ["docs"])
    admitted = await plan.check([chunk(k) for k in (*SERVED, OLDER_REVISION)], chunks=True)
    assert keys(admitted) == SERVED
    pools = await source_search.hydrate(plan, {"semantic": admitted}, model=MODEL, discovery=True)
    assert [h.row["content"] for h in pools["semantic"]] == ["text 0@10", "text 1@10"]
    proofs = SearchProofs(plan, MODEL, tuple(admitted))
    await proofs.check()
    assert proofs.fresh() and not plan.failed


async def test_a_copys_chunk_read_serves_every_chunk_of_the_revision(world, authority):
    """The copy is admitted as `knowledge.get` admits it, then read as an outline or a
    synthesis reads its chunks."""
    plan = await app.prepare("acme", ["docs"])
    [item] = await plan.check([{"namespace": MIRROR, "source_uri": URI}])
    read = await source_documents.chunks(plan, _checked(item), model=MODEL)
    assert read is not None and not plan.failed
    assert [h.row["content"] for h in read] == ["text 0@10", "text 1@10"]


async def test_a_parked_page_reads_every_chunk_of_the_revision(world, authority):
    plan = await app.prepare("acme", ["docs"])
    refs = [
        (
            i,
            {
                "ns": "docs",
                "uri": "gdrive:file",
                "stored": [MIRROR, URI],
                "chunk": idx,
                "doc_version": version,
                "revision": revision,
            },
        )
        for i, (idx, version, revision) in enumerate((*SERVED, OLDER_REVISION))
    ]
    found = await parked_reads._mirrored_chunks(plan, MODEL, refs)
    assert sorted(found) == [0, 1] and not plan.failed
    assert [found[i].content for i in (0, 1)] == ["text 0@10", "text 1@10"]


async def test_an_unrecorded_head_serves_no_chunk_to_a_reader_its_list_does_not_name(
    world, authority
):
    world["doc"]["access_json"] = to_json(AccessList(emails=("other@example.com",)))
    plan = await app.prepare("acme", ["docs"])
    assert await plan.check([chunk(k) for k in SERVED], chunks=True) == []


async def test_a_head_that_records_its_chunks_serves_only_their_version(world, monkeypatch):
    """A chunk of the head's revision written at another version (a write the commit
    refused) is not served while the head records its chunks, as `serving.serves` holds."""
    monkeypatch.setattr(app.pg, "enabled", lambda: True)
    world["doc"].update(revision=REVISION, version=11, ingested_at=INGESTED)
    world["heads"].return_value = {
        (MIRROR, URI): app.store.ReadHead(
            dict(world["doc"]), Serving(False, REVISION, REVISION, 10)
        )
    }
    plan = await app.prepare("acme", ["docs"])
    refused = (0, 9, REVISION)
    admitted = await plan.check([chunk(k) for k in (*SERVED, refused, OLDER_REVISION)], chunks=True)
    assert keys(admitted) == SERVED


async def test_two_live_versions_of_one_chunk_serve_one_hit_and_the_read_takes_the_newer(
    world, authority, monkeypatch
):
    """A write that recuts the head's revision before its commit (a hidden-text recheck, an
    edit's rechunk) leaves two live versions of a chunk of that revision, with the same
    text. A search serves the one it ranks first, once; the copy's chunk read serves the
    higher version."""
    world["live"].append(chunk((1, 12, REVISION)))
    ranked = [chunk(k) for k in ((1, 12, REVISION), (1, 10, REVISION), (0, 10, REVISION))]

    @asynccontextmanager
    async def candidates(_sql, _params) -> AsyncIterator[AsyncIterator[Any]]:
        async def each() -> AsyncIterator[dict[str, Any]]:
            for c in ranked:
                yield c

        yield each()

    async def no_ranges(*_a: Any, **_k: Any) -> None:
        return None

    async def statement(*_a: Any, **_k: Any) -> tuple[str, dict[str, Any]]:
        return "SELECT", {}

    monkeypatch.setattr(source_search, "_ranged", no_ranges)
    monkeypatch.setattr(source_search, "_statement", statement)
    monkeypatch.setattr(source_candidates, "candidates", candidates)
    plan = await app.prepare("acme", ["docs"])
    found = await source_search._first_admitted(
        plan, None, "semantic", plan.sources, plan.check, limit=10, ordinary=None
    )
    assert keys(found) == [(0, 10, REVISION), (1, 12, REVISION)] and not plan.failed
    [item] = await plan.check([{"namespace": MIRROR, "source_uri": URI}])
    read = await source_documents.chunks(plan, _checked(item), model=MODEL)
    assert read is not None and not plan.failed
    assert [h.row["content"] for h in read] == ["text 0@10", "text 1@12"]

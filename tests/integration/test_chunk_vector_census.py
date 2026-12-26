"""No read of a namespace whose coded copy is complete reads the `embedding` column of
`loom.chunks`, on a real ClickHouse, as the query log records the columns each statement
read. Each reads the copy's vectors instead, and the census fails if none did, so a read
that answered nothing cannot pass it.

The first census drives the server in this process: documents written through
`knowledge.upsert`, the document index worker's passes that copy them and mark the copy
complete, then searches of every kind through `knowledge.search` (hybrid, semantic under
filters, brute force, lexical, at a past time, with the rewrite leg), an edit and a text
written at a new address (the stored-vector lookup by address and by probe) and a move
through `knowledge.move`, each under a request id that names the census. Every statement
of those requests that reads a chunk's vector is an INSERT ... SELECT that copies it: the
move's copy rows (`copy_revision_rows`) among them. The census reads those requests'
statements alone, so a worker of another process on the same ClickHouse, whose reads may
fall back to the chunks, is not counted. The rewrite and literal legs tag their statements
with the leg's name alone (`set_query_tag`), which drops the request id, so this census
does not count them. The second calls each read on its own under a tag of its own: the
scans of every kind, the literal and the rewritten among them, the rewrite leg's pages
through the index, the copy and its clusters, the audience count's scan, the lexical
leg's distances, the lexical and exact-key tie groups, the lookup, the near-duplicate
check's pages and sections, and the `hnsw` build's recall check.

The access mirrors keep their vectors in the chunks: `tests/unit/test_chunk_vector_reads.py`
lists that read and every fallback.
"""

from __future__ import annotations

import dataclasses
import itertools
import uuid
from datetime import UTC, datetime
from typing import Any

import pytest

from server.core.ch import get_client, query_tag
from server.knowledge.app import lexical_leg, search, vector_copy_fill, vector_index_read
from server.knowledge.domain.near_duplicates import VectorPage
from server.knowledge.store import lexical
from server.knowledge.store import near_duplicates as nd_store
from server.knowledge.store import vector_copy as copy_repo
from tests.integration import _copy_vectors, _in_process
from tests.integration._copy_vectors import NAMESPACE, VERSION
from tests.integration._resources import unique_org

pytestmark = pytest.mark.usefixtures("ch_target_required")


MOVED = f"{NAMESPACE}-moved"


def _requested(ch_client: Any, marker: str) -> list[tuple[str, list[str], list[str], str]]:
    """The statements of the requests whose id holds `marker`, which an op's statements
    carry in their query tag (`request_ids.bind_request`): their kind, the tables and
    columns they read or wrote, and the head of their text."""
    ch_client.command("SYSTEM FLUSH LOGS query_log")
    return ch_client.query(
        "SELECT query_kind, tables, columns, substring(query, 1, 300) FROM system.query_log "
        "WHERE event_date >= yesterday() AND type = 'QueryFinish' "
        "AND position(log_comment, {marker:String}) > 0 ORDER BY event_time_microseconds",
        parameters={"marker": marker},
    ).result_rows


async def test_no_operation_over_a_complete_copy_reads_a_chunks_vector(
    ch_client: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    import httpx

    from server.auth.jwt import mint_token
    from server.core.vectors.index import state as index_state
    from server.embedding import get_embedder
    from server.knowledge.app import vector_copy_backfill, vector_index_build
    from server.knowledge.domain.vector_index import DOCUMENT_INDEX

    org, model = unique_org("copy-census-ops"), get_embedder().model_name
    _copy_vectors.copies_written(monkeypatch)
    monkeypatch.setattr(vector_copy_fill, "settle_ms", lambda: 0)
    token = mint_token(
        subject="census-bot",
        org=org,
        namespaces=[NAMESPACE, MOVED],
        roles=["writer"],
        ttl_seconds=600,
    )
    marker = f"census-{uuid.uuid4().hex[:12]}"
    request_ids = (f"{marker}-{n}" for n in itertools.count())

    async def op(
        client: httpx.AsyncClient, name: str, *, censused: bool = True, **body: Any
    ) -> dict[str, Any]:
        headers = {"Authorization": f"Bearer {token}"}
        if censused:
            headers["X-Request-Id"] = next(request_ids)
        r = await client.post(
            f"/v1/{name}",
            json={"org": org, "namespace": NAMESPACE, **body},
            headers=headers,
            timeout=120.0,
        )
        assert r.status_code == 200, (name, r.text[:500])
        return dict(r.json())

    async with _in_process.served(monkeypatch) as client:
        for i in range(8):
            uri = f"doc://{NAMESPACE}/{i}"
            # Written before the copy is complete: their lookups read the chunks.
            await op(
                client,
                "knowledge.upsert",
                censused=False,
                source_uri=uri,
                content=_copy_vectors.text(i, uri),
                tags=["field-notes"] if i % 2 else [],
            )
        vector_copy_backfill.reset()
        for _ in range(8):
            await vector_index_build.run_once()
            index_state.forget(DOCUMENT_INDEX, org)
            if await vector_copy_fill.copies_serve(org, [NAMESPACE], model=model):
                break
        else:
            raise AssertionError("the worker's passes left the copy incomplete")

        query = "herons and otters at the salt marsh"
        for asked in (
            {},
            {"search_mode": "semantic", "tags": ["field-notes"]},
            {"search_mode": "semantic", "uri_prefix": ["doc://docs/1", "doc://docs/2"]},
            {"search_mode": "semantic", "brute_force": True},
            {"search_mode": "lexical"},
            {"known_as_of": datetime.now(UTC).isoformat()},
            {"rewrite": "on"},
        ):
            # The namespace alone: the one the move writes to holds no copy, and a read
            # that takes it in takes every vector from the chunks.
            found = await op(
                client, "knowledge.search", query=query, top_k=3, namespace_scope="this", **asked
            )
            assert found["results"], asked
        edited = "doc://docs/2"
        await op(
            client,
            "knowledge.upsert",
            source_uri=edited,
            content=_copy_vectors.text(2, edited) + "\n\nTwo herons stayed.",
        )
        await op(
            client,
            "knowledge.upsert",
            source_uri="doc://docs/new",
            content=_copy_vectors.text(5, "doc://docs/5"),
        )
        moved = await op(client, "knowledge.move", to_namespace=MOVED, source_uris=["doc://docs/3"])
        assert moved["results"][0]["moved"], moved
        await _in_process.drain()

    logged = _requested(ch_client, marker)
    chunks, copy = _copy_vectors.logged("loom.chunks"), _copy_vectors.logged("loom.chunk_ivf")
    chunk_vectors = [
        (kind, tables, query)
        for kind, tables, columns, query in logged
        if f"{chunks}.embedding" in columns
    ]
    # A chunk's vector is only written: to the chunks, or by a fill that copies it into
    # the copy or the index, as the move's copy rows (`copy_revision_rows`) are.
    assert [row for row in chunk_vectors if row[0] != "Insert"] == []
    assert any(copy in tables and chunks in tables for _, tables, _ in chunk_vectors), (
        "the move's copy rows"
    )
    copied = [
        query
        for kind, _, columns, query in logged
        if kind == "Select" and f"{copy}.embedding" in columns
    ]
    # the seven searches, and the lookups of the two writes
    assert len(copied) >= 9, logged


@pytest.fixture
async def _stores_connected():
    async with _in_process.stores():
        yield


def _logged(ch_client: Any, tag: str) -> list[tuple[str, list[str], str]]:
    """The statements that finished under `tag`: their kind, the columns they read and
    the head of their text."""
    ch_client.command("SYSTEM FLUSH LOGS query_log")
    return ch_client.query(
        "SELECT query_kind, columns, substring(query, 1, 300) FROM system.query_log "
        "WHERE event_date >= yesterday() AND type = 'QueryFinish' "
        "AND startsWith(log_comment, {tag:String})",
        parameters={"tag": tag},
    ).result_rows


@pytest.mark.usefixtures("_stores_connected")
async def test_no_read_over_a_complete_copy_reads_a_chunks_vector(
    ch_client: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.knowledge.store import vector_index as index_repo

    written = await _copy_vectors.write(unique_org("copy-census"))
    _copy_vectors.serving(monkeypatch, written.org)["on"] = True

    # A clustered read short of its candidates asks whether the copy is still complete:
    # `fill_copy` writes no `copy/documents` row, and the copy holds every chunk.
    async def complete_copies(org: str, namespaces: Any, *, model: str) -> set[str]:
        return set(namespaces)

    monkeypatch.setattr(vector_copy_fill, "complete_copies", complete_copies)
    q = await _copy_vectors.past_time_query(written, _copy_vectors.text(2, written.uris[2]))
    now = dataclasses.replace(q, record_ns=None)
    ch = get_client()
    # The index rows the recall check takes its stored vector from.
    await index_repo.fill(
        written.org,
        NAMESPACE,
        model=written.model,
        dim=written.dim,
        after="",
        upto="doc://z",
        rows=100,
    )
    rewritten = search.rewrite_query(dataclasses.replace(now, rewrite_vec=q.query_vec[::-1]))
    tag = f"test.copy_census {written.org} {uuid.uuid4().hex[:8]}"
    with query_tag(tag):
        hits = await search._scan(q, ch)
        assert hits
        for scanned in (
            dataclasses.replace(now, brute_force=True),
            dataclasses.replace(now, uri_prefixes=["doc://docs/"]),
            dataclasses.replace(now, literals=("herons",), literal_leg=True),
            dataclasses.replace(now, include_hidden=True),
            rewritten,
        ):
            assert await search._scan(scanned, ch), scanned
        # The rewrite leg's pages through the index, the copy and its clusters, which
        # measure each hit from the query on its copy row. A page answers no hits for a
        # failed read.
        ns = (NAMESPACE,)
        count = vector_index_read._candidates(rewritten)
        graph = vector_index_read.Plan((vector_index_read.LegPlan(NAMESPACE, "hnsw", count=count),))
        for paged in (
            (await vector_index_read.page(rewritten, graph, ch)).hits,
            await vector_index_read.copy_page(rewritten, ns, ch, exact=False),
            await vector_index_read.copy_page(rewritten, ns, ch, exact=True),
            (await vector_index_read.ivf_page(rewritten, ns, ch)).hits,
        ):
            assert paged and all(hit.query_distance is not None for hit in paged), paged
        assert await search._cut_scan(now, ch)
        assert await lexical_leg.distances(q, hits, ch=ch)
        where, common = await search._where(q, ch)
        scored = lexical_leg._scored(q, common)
        await lexical.tie_group(ch, where, scored, bits=0, places=3, copy=True)
        await lexical.keys_tie_group(
            ch,
            where,
            {**common, "query_keys": ["herons"]},
            matched_n=1,
            places=3,
            page_rows=3,
            copy=True,
        )
        for at in (list(written.uris), None):
            assert await copy_repo.vectors_by_input(
                written.org,
                NAMESPACE,
                written.model,
                written.dim,
                list(written.digests[:2]),
                from_copy=True,
                source_uris=at,
            )
        uris = written.uris[:2]
        page = VectorPage(uris=uris, versions=(VERSION,) * 2, doc_ords=(0, 1), rows=2)
        assert await nd_store.section_vectors_page(
            written.org, NAMESPACE, model=written.model, dim=written.dim, page=page, copy=True
        )
        assert await nd_store.section_vectors(
            written.org,
            NAMESPACE,
            model=written.model,
            dim=written.dim,
            sections=[(uri, 0, "") for uri in uris],
            versions=dict.fromkeys(uris, VERSION),
            copy=True,
        )
        assert await index_repo.exact_neighbours(
            written.org,
            NAMESPACE,
            model=written.model,
            dim=written.dim,
            of=(written.uris[0], 0, VERSION),
            count=3,
            from_copy=True,
        )
    logged = _logged(ch_client, tag)
    vector_reads = [
        (kind, query)
        for kind, columns, query in logged
        if _copy_vectors.logged("loom.chunks.embedding") in columns
    ]
    assert vector_reads == [], "\n".join(query for _kind, query in vector_reads)
    copied = [
        query
        for _kind, columns, query in logged
        if _copy_vectors.logged("loom.chunk_ivf.embedding") in columns
    ]
    # six scans, the rewrite leg's four pages' distances and the three copy pages'
    # candidates, the audience count, the distances, the two groups, two lookups, a page,
    # its sections and the recall check's exact neighbours
    assert len(copied) >= 22, logged

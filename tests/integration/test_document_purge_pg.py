"""The document purge under the Postgres authority, against a server run with
LOOM_STORAGE_AUTHORITY=postgres: a purged document has no head or delivery left in
Postgres, the removed `doc_id` and every older one ClickHouse still holds are kept as
evidence, and a write built from a version read before the purge is refused
(`DocumentErased`), so nothing republishes it.

Skipped against a server of the ClickHouse authority.
"""

from __future__ import annotations

import os
import time
import uuid
from collections.abc import AsyncIterator
from typing import Any

import httpx
import pytest

from tests.integration._resources import unique_org
from tests.unit.document_admission import admitting

pytestmark = pytest.mark.asyncio


@pytest.fixture
async def pg_conn(control_plane_url: str) -> AsyncIterator[Any]:
    """A connection to the Postgres authority the server under test runs on; skips
    otherwise."""
    import asyncpg

    from server.core import pg
    from server.core.ch import get_client

    dsn = os.environ.get("LOOM_PG_DSN") or pytest.skip("LOOM_PG_DSN not set")
    async with httpx.AsyncClient(base_url=control_plane_url, timeout=10) as c:
        health = (await c.get("/v1/health")).json()
    if health.get("storage_authority") != "postgres":
        pytest.skip("the server under test is not of the Postgres authority")
    assert pg.enabled(), "the pytest process needs LOOM_STORAGE_AUTHORITY=postgres too"
    conn = await asyncpg.connect(dsn)
    await pg.init_connection(conn)
    ch = get_client()
    await ch.connect()
    try:
        yield conn
    finally:
        await ch.disconnect()
        await pg.close_pool()
        await conn.close()


async def _add(org: str, ns: str, uri: str, content: str) -> None:
    from server.knowledge.api.models_knowledge import KnowledgeUpsertInput
    from server.knowledge.app.writes import handle_knowledge_upsert

    out = await handle_knowledge_upsert(
        KnowledgeUpsertInput(org=org, namespace=ns, source_uri=uri, content=content)
    )
    assert out.written, out


async def _doc_ids(org: str, ns: str, uri: str) -> set[str]:
    """The doc_ids of every version of the address ClickHouse holds, no FINAL."""
    from server.core.ch import get_client

    rows = await get_client().query_all(
        "SELECT toString(doc_id) AS doc_id FROM loom.documents WHERE org = {o:String}"
        " AND namespace = {n:String} AND source_uri = {u:String}",
        {"o": org, "n": ns, "u": uri},
    )
    return {str(r["doc_id"]) for r in rows}


async def test_a_purge_leaves_no_head_and_fences_the_ids_it_finds(pg_conn: Any) -> None:
    from server.knowledge.app import document_removals
    from server.knowledge.domain.removals import NoHolds
    from server.knowledge.store import documents as documents_repo
    from server.knowledge.store import pg_documents
    from server.knowledge.workers import document_purge as worker

    org, ns, uri = unique_org("pgpurge"), f"kb-{uuid.uuid4().hex[:8]}", "notes/plan.md"
    await _add(org, ns, uri, "The first plan names a customer.")
    first = await documents_repo.get_one(org, ns, uri)
    await _add(org, ns, uri, "The second plan names a price.")
    read = await documents_repo.get_one(org, ns, uri)
    assert first is not None and read is not None and first.doc_id != read.doc_id

    removed = await document_removals.privacy_remove(
        org, ns, [uri], cause="optout", source=None, pass_id="p1", actor="worker:t", held=NoHolds()
    )
    assert removed.removed == [uri]
    records = await document_removals.removals_where(org, ns, state="removed", limit=10)
    # A merge may already have collapsed the first revision: the purge fences the ids
    # ClickHouse holds, every version read, and the one the removal recorded.
    held = await _doc_ids(org, ns, uri)
    assert await worker._purge_batch(org, ns, records, "p2") == (1, 0)

    for table in ("knowledge_heads", "knowledge_deliveries"):
        left = await pg_conn.fetchval(
            f"SELECT count(*) FROM loom.{table} WHERE org = $1 AND namespace = $2"
            " AND source_uri = $3",
            org,
            ns,
            uri,
        )
        assert left == 0, table
    kept = {
        str(r["doc_id"])
        for r in await pg_conn.fetch(
            "SELECT doc_id FROM loom.erased_documents WHERE org = $1 AND namespace = $2",
            org,
            ns,
        )
    }
    assert {read.doc_id, *held} <= kept

    late = documents_repo.build_document_row(read, version=time.time_ns(), title="edited")
    with pytest.raises(pg_documents.DocumentErased):
        await documents_repo.insert_one(late, admission=admitting(late), over=read.version)
    assert await documents_repo.get_one(org, ns, uri) is None
    (record,) = await document_removals.removals_where(org, ns, state="purged", limit=10)
    assert record.cause == "optout"

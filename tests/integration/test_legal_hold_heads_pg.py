"""A legal hold read by address under the Postgres authority, against Postgres on a
database of the test's own (LOOM_PG_DSN) and the ClickHouse the run names: the read counts
the `source:` tags of the head committed in Postgres at an address, whether its delivery
is owed or settled and whether the head is live or deleted, a document purge's hold read
keeps the original a stored version names at such an address, and the retired-version
purge keeps the retired versions at such an address (server/knowledge/store/legal_holds.py,
server/knowledge/app/legal_holds.py, server/knowledge/workers/retired_purge.py).

A defect this fails on: the keyed read of the heads answering no `tags` for the columns
the hold read asks, a head whose delivery settled or a deleted head read as holding no
name, an address with no head answered, an original kept or let go by the head
ClickHouse stores alone, and a retired version kept or purged by the head ClickHouse
stores alone."""

from __future__ import annotations

import hashlib
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from typing import Any
from uuid import uuid4

import pytest

from server.core import governance_journal, pg
from server.knowledge.app import legal_holds
from server.knowledge.store import legal_holds as store
from server.knowledge.store import pg_documents
from server.knowledge.workers import retired_purge as worker
from server.settings import settings
from tests.integration._pg_database import own_database
from tests.integration._resources import unique_org

pytestmark = pytest.mark.asyncio

NS = "team"
OWED, SETTLED, DELETED = "docs://owed.md", "docs://settled.md", "docs://deleted.md"
OTHER, NO_HEAD = "docs://other.md", "docs://none.md"


@pytest.fixture
async def dsn(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[str]:
    async with own_database() as target:
        # A pool an earlier test opened is on the shared database, where a pooled read
        # would find none of this test's heads.
        await pg.close_pool()
        monkeypatch.setattr(settings, "pg_dsn", target)
        monkeypatch.setattr(settings, "storage_authority", "postgres")
        try:
            yield target
        finally:
            await pg.close_pool()


@pytest.fixture
async def ch(dsn: str) -> AsyncIterator[Any]:
    from server.core.ch import get_client

    client = get_client()
    await client.connect()
    try:
        yield client
    finally:
        await client.disconnect()


def _sha(uri: str) -> str:
    return hashlib.sha256(uri.encode()).hexdigest()


def _stored(org: str, uri: str) -> dict[str, Any]:
    """The one version ClickHouse stores at `uri`: under no tag, naming an original."""
    return {
        "org": org,
        "namespace": NS,
        "source_uri": uri,
        "doc_id": str(uuid4()),
        "tags": [],
        "version": 1,
        "revision": 1,
        "superseded_at": None,
        "ingested_at": datetime.now(UTC).replace(microsecond=0),
        "blob_path": _sha(uri),
    }


def _committed(org: str, uri: str, tags: list[str]) -> dict[str, Any]:
    """The version a write commits in Postgres at `uri`, under `tags`."""
    row = {"org": org, "namespace": NS, "source_uri": uri, "doc_id": uuid4().hex}
    return {**row, "version": 2, "revision": 2, "user_id": "-", "tags": tags}


def _hold_on_plans(org: str) -> dict[str, Any]:
    """The row of the namespace's one active hold, on the source `plans`."""
    now, by = datetime.now(UTC).replace(tzinfo=None), "human:ana@example.com"
    hold = {"org": org, "namespace": NS, "hold_no": 1, "state": "active", "reason": "M"}
    hold |= {"targets": [("source", "plans", "")], "placed_by": by, "placed_at": now}
    return hold | {"updated_by": by, "updated_at": now, "version": 1}


async def test_a_hold_read_by_address_counts_the_heads_committed_in_postgres(ch: Any) -> None:
    """Four heads committed in Postgres: three tagged `source:plans` (one whose delivery
    is owed, one whose delivery settled, one deleted with its delivery settled) and one
    owed under another source; a fifth address has no head. ClickHouse stores one older
    version, under no tag, at the owed address and at the other source's, each naming an
    original. One active hold names the source `plans`."""
    org = unique_org("hold-heads-pg")
    # The two owed heads as a write commits them, with the delivery each owes.
    owed = [_committed(org, OWED, ["source:plans"]), _committed(org, OTHER, ["source:notes"])]
    await pg_documents.commit(owed, over={}, targets={OWED: 1, OTHER: 1})
    published = {SETTLED: (["source:plans", "team"], False), DELETED: (["source:plans"], True)}
    for uri, (tags, deleted) in published.items():
        row = {"source_uri": uri, "version": 2, "tags": tags}
        await pg.execute(
            "INSERT INTO loom.knowledge_heads (org, namespace, source_uri, version, revision, "
            "deleted, user_id, row) VALUES ($1, $2, $3, 2, 2, $4, '-', $5::jsonb)",
            org,
            NS,
            uri,
            deleted,
            row,
        )
        await pg.execute(
            "INSERT INTO loom.knowledge_deliveries (org, namespace, source_uri, version, "
            "user_id, row, targets, lease_until, settled) "
            "VALUES ($1, $2, $3, 2, '-', $4::jsonb, 1, now(), true)",
            org,
            NS,
            uri,
            row,
        )
    deliveries = await pg.fetch(
        "SELECT source_uri, settled FROM loom.knowledge_deliveries WHERE org = $1", org
    )
    assert {r["source_uri"]: r["settled"] for r in deliveries} == {
        OWED: False,
        OTHER: False,
        SETTLED: True,
        DELETED: True,
    }
    await ch.insert(
        "loom.documents", [_stored(org, OWED), _stored(org, OTHER)], settings={"async_insert": 0}
    )
    await ch.insert("loom.legal_holds", [_hold_on_plans(org)], settings={"async_insert": 0})
    uris = [OWED, SETTLED, DELETED, OTHER, NO_HEAD]

    assert await store.committed_names_of(org, NS, uris) == {
        OWED: frozenset({"plans"}),
        SETTLED: frozenset({"plans"}),
        DELETED: frozenset({"plans"}),
        OTHER: frozenset({"notes"}),
    }
    assert await store.source_tags_of(org, NS, uris, ch=ch) == {
        OWED: (frozenset(), ""),
        OTHER: (frozenset(), ""),
    }
    assert await legal_holds.held_documents(org, NS, uris) == {
        OWED: (1,),
        SETTLED: (1,),
        DELETED: (1,),
    }
    assert await store.addresses_naming(org, NS, [_sha(OWED), _sha(NO_HEAD)], ch=ch) == {
        OWED: [_sha(OWED)]
    }
    assert await store.held_originals(org, NS, [_sha(OWED), _sha(OTHER)], ch=ch) == {_sha(OWED)}


async def test_the_retired_version_purge_keeps_an_address_a_committed_head_puts_under_a_hold(
    ch: Any,
) -> None:
    """Two heads committed in Postgres, their deliveries owed: one tagged `source:plans`
    and one under another source. ClickHouse stores one older imported version of each,
    under no tag, and the retirement row of one version at each address. One active hold
    names the source `plans`."""
    org = unique_org("hold-purge-pg")
    owed = [_committed(org, OWED, ["source:plans"]), _committed(org, OTHER, ["source:notes"])]
    await pg_documents.commit(owed, over={}, targets={OWED: 1, OTHER: 1})
    stored = [_stored(org, uri) | {"source_class": "imported"} for uri in (OWED, OTHER)]
    await ch.insert("loom.documents", stored, settings={"async_insert": 0})
    await ch.insert("loom.legal_holds", [_hold_on_plans(org)], settings={"async_insert": 0})
    keys = [(org, NS, "fake-ngram-1024", uri, 1) for uri in (OTHER, OWED)]
    retired = datetime.now(UTC).replace(tzinfo=None, microsecond=0)
    names = ("org", "namespace", "embedding_model", "source_uri", "doc_version")
    rows = [dict(zip(names, key, strict=True)) | {"superseded_at": retired} for key in keys]
    await ch.insert("loom.chunk_supersessions", rows, settings={"async_insert": 0})

    result = worker.Purged()
    bounds = worker._Bounds(deleted_before=retired, written_before=2)
    with governance_journal.not_journalled("knowledge.retired_purge"):  # as the pass runs
        assert await worker._purge_namespace(ch, org, NS, keys, bounds, result, held=True)
    assert (result.purged, result.kept) == (1, 1)
    left = await ch.query_all(
        "SELECT source_uri, doc_version FROM loom.chunk_supersessions FINAL "
        "WHERE org = {org:String}",
        params={"org": org},
    )
    assert [(r["source_uri"], r["doc_version"]) for r in left] == [(OWED, 1)]

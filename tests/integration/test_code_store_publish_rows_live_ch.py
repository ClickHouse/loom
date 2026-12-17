"""A pinned member's publish never replaces a store row that holds a vector with one that
holds none (real ClickHouse).

While a sweep generation is open (`floor` is its mark), a store row at or below the mark
that the member does not name is written fresh above it, so the reclaim cannot take it. The
copy is the member's row as it is: a member whose own row is not embedded yet would put a
stub over the row a sibling embedded, and every other member's vector leg would lose the
chunk until the embed pass filled it again.
"""

from __future__ import annotations

import os
from collections.abc import AsyncIterator
from typing import Any

import pytest

from server.code.app.index import id_seed
from server.code.store.index import CodeRepo
from server.code.store.index.rows import version_now
from tests.integration._resources import unique_org

pytestmark = pytest.mark.asyncio

PATH = "src/lib.py"
BODY = b"def helper():\n    return 1\n\n\ndef other():\n    return 2\n"
TABLE = "loom.code_chunks"


@pytest.fixture
async def env(ch_client: Any) -> AsyncIterator[Any]:
    from server.code.app.index.ingest import ingest_file
    from server.core.ch import get_client
    from server.embedding.fake import FakeNGramEmbedder
    from server.settings import settings

    await get_client().connect()
    embedder = FakeNGramEmbedder(dim=settings.embedding_dim)
    org, tag = unique_org("store-rows"), os.urandom(4).hex()
    source, member, store = f"code-src-{tag}", f"code-dev-{tag}", "crs-" + os.urandom(12).hex()
    id_seed.reset()
    # The source namespace holds its own, embedded rows (no store names it).
    await ingest_file(
        CodeRepo(),
        org,
        source,
        path=PATH,
        source=BODY,
        commit_sha="a" * 40,
        embedding_model=embedder.model_name,
        embedder=embedder,
    )
    try:
        yield CodeRepo(), org, source, member, store
    finally:
        id_seed.reset()
        for ns in (source, member, store):
            ch_client.command(
                f"ALTER TABLE {TABLE} DELETE WHERE org = {{o:String}} AND namespace = {{n:String}}"
                " SETTINGS mutations_sync = 1",
                parameters={"o": org, "n": ns},
            )


async def _copy(org: str, source: str, to: str, *, vector: bool, version: int) -> None:
    """The source's live rows as `to`'s, with or without their vectors."""
    from server.core.ch import get_client

    stub = (
        ""
        if vector
        else ", arrayMap(x -> toBFloat16(0), embedding) AS embedding, 0 AS embedding_dim"
    )
    await get_client().execute(
        f"INSERT INTO {TABLE} SELECT * REPLACE ({{to:String}} AS namespace,"
        f" {{v:UInt64}} AS version{stub}) FROM (SELECT * FROM {TABLE} FINAL"
        " WHERE org = {org:String} AND namespace = {src:String} AND tombstoned_at IS NULL)",
        {"org": org, "src": source, "to": to, "v": version},
    )


async def _rows(org: str, ns: str) -> list[dict[str, Any]]:
    from server.core.ch import get_client

    rows: list[dict[str, Any]] = await get_client().query_all(
        "SELECT chunk_id, embedding_dim AS dim, version"
        f" FROM {TABLE} FINAL WHERE org = {{o:String}} AND namespace = {{n:String}}"
        " AND tombstoned_at IS NULL ORDER BY chunk_id",
        {"o": org, "n": ns},
    )
    return rows


async def test_a_stub_does_not_replace_a_store_row_that_holds_a_vector(env: Any) -> None:
    repo, org, source, member, store = env
    held = version_now()
    await _copy(org, source, store, vector=True, version=held)  # a sibling embedded them
    await _copy(org, source, member, vector=False, version=held)  # the member's are stubs
    before = await _rows(org, store)
    assert before and all(r["dim"] > 0 for r in before)
    mark = version_now()  # a generation opened after the store rows were written
    n = await repo.publish_store_rows(
        org, member, store, [PATH], TABLE, floor=mark, version=version_now()
    )
    after = await _rows(org, store)
    assert n == len(before), "every marked row the member does not name is written fresh"
    assert [r["chunk_id"] for r in after] == [r["chunk_id"] for r in before]
    assert all(r["dim"] > 0 for r in after), "the vector survived the rewrite"
    assert all(a["version"] > mark for a in after), "above the mark, out of the reclaim's reach"


async def test_an_embedded_member_row_replaces_a_store_stub(env: Any) -> None:
    repo, org, source, member, store = env
    held = version_now()
    await _copy(org, source, store, vector=False, version=held)
    await _copy(org, source, member, vector=True, version=held)
    mark = version_now()
    await repo.publish_store_rows(
        org, member, store, [PATH], TABLE, floor=mark, version=version_now()
    )
    after = await _rows(org, store)
    assert after and all(r["dim"] > 0 for r in after), "the store takes the member's vector"


async def test_a_row_above_the_mark_is_left_as_it_is(env: Any) -> None:
    repo, org, source, member, store = env
    await _copy(org, source, member, vector=False, version=version_now())
    await _copy(org, source, store, vector=True, version=version_now())
    before = await _rows(org, store)
    n = await repo.publish_store_rows(
        org, member, store, [PATH], TABLE, floor=0, version=version_now()
    )
    assert n == 0 and await _rows(org, store) == before


TWIN = "loom.code_chunks_prefix"


async def test_a_gap_in_the_prefix_twin_is_a_gap(env: Any, ch_client: Any) -> None:
    """The publication copies the prefix twin and every model's vector table; the gap
    check that stamps it looks at all of them, not at the served table alone."""
    from server.core.ch import get_client

    repo, org, source, member, store = env
    held = version_now()
    await _copy(org, source, member, vector=True, version=held)
    await _copy(org, source, store, vector=True, version=held)
    try:
        # The member holds twin rows (the leading 8 values of its vectors); the store none.
        await get_client().execute(
            f"INSERT INTO {TWIN} (org, namespace, embedding_model, path, chunk_id, scope, kind,"
            " start_line, end_line, embedding, embedding_dim, indexed_commit, version)"
            " SELECT org, {to:String}, embedding_model, path, chunk_id, scope, kind, start_line,"
            " end_line, arraySlice(embedding, 1, 8), 8, indexed_commit, {v:UInt64}"
            f" FROM {TABLE} FINAL WHERE org = {{org:String}} AND namespace = {{src:String}}"
            " AND tombstoned_at IS NULL",
            {"org": org, "src": source, "to": member, "v": version_now()},
        )
        served_only = await repo.publish_gaps(org, member, store, [PATH], TABLE)
        every_table = await repo.publish_gaps(
            org, member, store, [PATH], TABLE, tables=[TABLE, TWIN]
        )
        assert served_only["store_lacks"] == 0
        assert every_table["store_lacks"] > 0, "the twin's rows the store lacks are gaps"
    finally:
        for ns in (source, member):  # the fixture clears the served table only
            ch_client.command(
                f"ALTER TABLE {TWIN} DELETE WHERE org = {{o:String}} AND namespace = {{n:String}}"
                " SETTINGS mutations_sync = 1",
                parameters={"o": org, "n": ns},
            )


async def test_the_top_version_the_marker_must_equal_covers_every_table(
    env: Any, ch_client: Any
) -> None:
    """A write to a table other than the served one (the twin, a second model's vector
    table) moves the pair a publication stamps, so a source that changes only there is
    published again."""
    from server.core.ch import get_client

    repo, org, source, member, _store = env
    await _copy(org, source, member, vector=True, version=version_now())
    served_top = await repo.own_top_version(org, member, [TABLE])
    assert served_top > 0
    later = version_now()
    try:
        await get_client().execute(
            f"INSERT INTO {TWIN} (org, namespace, embedding_model, path, chunk_id, scope, kind,"
            " start_line, end_line, embedding, embedding_dim, indexed_commit, version)"
            " SELECT org, namespace, embedding_model, path, chunk_id, scope, kind, start_line,"
            " end_line, arraySlice(embedding, 1, 8), 8, indexed_commit, {v:UInt64}"
            f" FROM {TABLE} FINAL WHERE org = {{org:String}} AND namespace = {{ns:String}}"
            " AND tombstoned_at IS NULL",
            {"org": org, "ns": member, "v": later},
        )
        assert await repo.own_top_version(org, member, [TABLE]) == served_top
        assert await repo.own_top_version(org, member, [TABLE, TWIN]) == later
    finally:
        ch_client.command(
            f"ALTER TABLE {TWIN} DELETE WHERE org = {{o:String}} AND namespace = {{n:String}}"
            " SETTINGS mutations_sync = 1",
            parameters={"o": org, "n": member},
        )

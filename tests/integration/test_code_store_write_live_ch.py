"""Members of a multi-branch repository write their chunks into its store: adopt or write.

Two members ingest one file. The first writes each chunk once into the store and names
it; the second adopts: it writes its own member rows and no chunk row, so the store
row's `version` is the first writer's after the second member's ingest, its re-ingest
(a heal re-ingests a file through the same path) and a moved chunk. A chunk a member's
file no longer has tombstones that member's row only. While a sweep generation is
open, a marked row the member does not name is written fresh, above the mark, never
adopted (server/code/app/index/store_write.py).
"""

from __future__ import annotations

import os
from collections.abc import AsyncIterator
from typing import Any

import pytest

from server.code.domain.index import stores
from server.code.store.index import CodeRepo, content_store
from server.code.store.index.store_reclaim import Mark
from tests.integration._resources import unique_org
from tests.integration._store_registry import seed_registry

pytestmark = pytest.mark.asyncio

PATH = "src/lib.py"
BODY = b"def helper():\n    return 1\n\n\ndef other():\n    return 2\n"
MOVED = b'"""Helpers."""\n\n\ndef helper():\n    return 1\n\n\ndef other():\n    return 2\n'
SHORTER = b"def helper():\n    return 1\n"


@pytest.fixture
async def env(ch_client: Any, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Any]:
    from server.code.app.index import id_seed
    from server.core.ch import get_client
    from server.embedding.fake import FakeNGramEmbedder
    from server.settings import settings

    await get_client().connect()
    embedder = FakeNGramEmbedder(dim=settings.embedding_dim)
    org, tag = unique_org("store-write"), os.urandom(4).hex()
    store = "crs-" + os.urandom(12).hex()
    main, dev = f"code-main-{tag}", f"code-dev-{tag}"
    from server.code.app.index import repo_registry

    await seed_registry(
        CodeRepo(),
        [
            {
                "org": org,
                "namespace": store,
                "row_kind": "repository",
                "store": store,
                "repository": store,
                "id_seed": main,
                "trunk_namespace": main,
                "active": True,
            }
        ]
        + [
            {
                "org": org,
                "namespace": ns,
                "row_kind": "member",
                "repository": store,
                "store": store,
                "id_seed": "",
                "trunk_namespace": "",
                "active": True,
            }
            for ns in (main, dev)
        ],
    )
    assert await repo_registry.read_stores()

    async def eligible(_org: str, _ns: str) -> bool:
        return True

    monkeypatch.setattr(content_store, "member_eligible", eligible)
    id_seed.reset()
    try:
        yield CodeRepo(), org, store, main, dev, embedder
    finally:
        stores.set_store_rows([])
        id_seed.reset()
        for table in ("loom.code_chunks", "loom.code_chunk_members"):
            for ns in (store, main, dev):
                ch_client.command(
                    f"ALTER TABLE {table} DELETE WHERE org = {{o:String}} AND namespace = {{n:String}}"
                    " SETTINGS mutations_sync = 1",
                    parameters={"o": org, "n": ns},
                )


async def _ingest(repo: Any, org: str, ns: str, body: bytes, embedder: Any, sha: str) -> Any:
    from server.code.app.index.ingest import ingest_file

    return await ingest_file(
        repo,
        org,
        ns,
        path=PATH,
        source=body,
        commit_sha=sha,
        embedding_model=embedder.model_name,
        embedder=embedder,
    )


async def _store_rows(ch: Any, org: str, store: str) -> dict[str, int]:
    rows = await ch.query_all(
        "SELECT chunk_id, version FROM loom.code_chunks FINAL WHERE org = {o:String}"
        " AND namespace = {s:String} AND tombstoned_at IS NULL",
        {"o": org, "s": store},
    )
    return {str(r["chunk_id"]): int(r["version"]) for r in rows}


async def _member_rows(ch: Any, org: str, ns: str) -> dict[str, tuple[int, int, bool]]:
    rows = await ch.query_all(
        "SELECT chunk_id, start_line, end_line, tombstoned_at IS NOT NULL AS gone"
        " FROM loom.code_chunk_members FINAL WHERE org = {o:String} AND namespace = {n:String}",
        {"o": org, "n": ns},
    )
    return {
        str(r["chunk_id"]): (int(r["start_line"]), int(r["end_line"]), bool(r["gone"]))
        for r in rows
    }


async def _own_chunk_rows(ch: Any, org: str, ns: str) -> int:
    row = await ch.query_one(
        "SELECT count() AS n FROM loom.code_chunks WHERE org = {o:String} AND namespace = {n:String}",
        {"o": org, "n": ns},
    )
    return int((row or {}).get("n") or 0)


async def test_a_second_member_adopts_and_never_re_versions_a_store_row(env) -> None:
    repo, org, store, main, dev, embedder = env
    ch = repo._ch
    await _ingest(repo, org, main, BODY, embedder, "a" * 40)
    first = await _store_rows(ch, org, store)
    assert len(first) == 2, first
    assert set(await _member_rows(ch, org, main)) == set(first)

    stats = await _ingest(repo, org, dev, BODY, embedder, "b" * 40)
    assert stats.chunks_new == 0 and stats.embedded == 0
    assert set(await _member_rows(ch, org, dev)) == set(first)
    # the re-ingest a heal or a backfill runs, then a move of both chunks
    await _ingest(repo, org, dev, BODY, embedder, "b" * 40)
    await _ingest(repo, org, dev, MOVED, embedder, "c" * 40)
    after = await _store_rows(ch, org, store)
    assert {cid: after[cid] for cid in first} == first
    # the moved file's new chunk (its docstring) is written once, by dev
    assert len(after) == len(first) + 1
    moved = await _member_rows(ch, org, dev)
    assert sorted(moved[cid][0] for cid in first) == [4, 8]
    assert sorted(v[0] for v in (await _member_rows(ch, org, main)).values()) == [1, 5]
    # nothing is written under a member's own namespace
    assert await _own_chunk_rows(ch, org, main) == 0
    assert await _own_chunk_rows(ch, org, dev) == 0
    # each member reads its own lines through the store
    model = embedder.model_name
    read = {
        str(r["chunk_id"]): int(r["start_line"])
        for r in await repo.live_chunks_for_path(org, dev, PATH, model)
    }
    assert sorted(read[cid] for cid in first) == [4, 8]
    assert sorted(
        int(r["start_line"]) for r in await repo.live_chunks_for_path(org, main, PATH, model)
    ) == [1, 5]


async def test_a_chunk_a_member_drops_tombstones_its_own_row_only(env) -> None:
    repo, org, store, main, dev, embedder = env
    ch = repo._ch
    await _ingest(repo, org, main, BODY, embedder, "a" * 40)
    await _ingest(repo, org, dev, BODY, embedder, "b" * 40)
    first = await _store_rows(ch, org, store)

    await _ingest(repo, org, dev, SHORTER, embedder, "c" * 40)
    gone = [cid for cid, v in (await _member_rows(ch, org, dev)).items() if v[2]]
    assert len(gone) == 1
    assert await _store_rows(ch, org, store) == first
    assert not any(v[2] for v in (await _member_rows(ch, org, main)).values())


async def test_a_member_that_stops_qualifying_moves_out_to_content_of_its_own(
    env, monkeypatch
) -> None:
    """The member answers INDEXING while it no longer qualifies; the move copies what
    it reads into its own namespace, switches its membership (it then reads its own
    rows, the same chunks at its own lines), and drops its member rows only once every
    live process reports the switch's registry version."""
    from server.code.app.index.store_control.keeper import fleet as store_fleet
    from server.code.app.index.store_control.keeper import move as store_move
    from server.core import instances
    from server.core.errors import IndexingError
    from tests.integration import _store_fleet_fakes as fleet_fakes

    repo, org, store, main, dev, embedder = env
    ch = repo._ch
    model = embedder.model_name
    # The move copies only once every live process reads stores (`store_fleet`).
    monkeypatch.setattr(store_fleet, "fleet_reads_stores", fleet_fakes.reads(True))
    await _ingest(repo, org, main, BODY, embedder, "a" * 40)
    await _ingest(repo, org, dev, MOVED, embedder, "b" * 40)
    shared = await repo.live_chunks_for_path(org, dev, PATH, model)
    first = await _store_rows(ch, org, store)
    main_names = set(await _member_rows(ch, org, main))

    async def eligible(_org: str, ns: str) -> bool:
        return ns != dev

    monkeypatch.setattr(content_store, "member_eligible", eligible)
    with pytest.raises(IndexingError):
        await repo.live_chunks_for_path(org, dev, PATH, model)

    async def another_process(_ch: Any, *, all_deployments: bool = False) -> list[dict[str, Any]]:
        return [{"instance_id": "another-process"}]

    monkeypatch.setattr(instances, "read_live", another_process)
    assert await store_move.move_out(org, dev, repo=repo) == store_move.SWITCHED
    assert stores.store_of(org, dev) == ""
    own = await repo.live_chunks_for_path(org, dev, PATH, model)

    def key(rows: list[dict[str, Any]]) -> list[tuple[Any, ...]]:
        return sorted(
            (str(r["chunk_id"]), int(r["start_line"]), int(r["end_line"]), str(r["content"]))
            for r in rows
        )

    assert key(own) == key(shared)
    assert await _own_chunk_rows(ch, org, dev) > 0
    # another process may still map dev to the store: its member rows stay
    assert await _member_rows(ch, org, dev)
    assert await store_move.move_out(org, dev, repo=repo) == store_move.SWITCHED

    async def this_process(_ch: Any, *, all_deployments: bool = False) -> list[dict[str, Any]]:
        return [{"instance_id": instances.instance_id()}]

    monkeypatch.setattr(instances, "read_live", this_process)
    assert await store_move.move_out(org, dev, repo=repo) == ""
    assert await _member_rows(ch, org, dev) == {}
    assert (org, dev) not in await store_move.pending(repo)
    # the store rows main names are untouched
    assert await _store_rows(ch, org, store) == first
    assert set(await _member_rows(ch, org, main)) == main_names


async def test_a_marked_row_under_an_open_generation_is_written_fresh(env) -> None:
    repo, org, store, main, dev, embedder = env
    ch = repo._ch
    await _ingest(repo, org, main, BODY, embedder, "a" * 40)
    first = await _store_rows(ch, org, store)
    mark_version = max(first.values()) + 1
    await repo.set_store_mark(org, store, Mark(generation=1, mark_version=mark_version, open=True))

    await _ingest(repo, org, dev, BODY, embedder, "b" * 40)
    after = await _store_rows(ch, org, store)
    assert set(after) == set(first)
    assert all(v > mark_version for v in after.values()), (after, mark_version)
    # the path is pinned: a reclaim under that generation keeps every row
    reclaimed = await repo.reclaim_store_rows(org, store, mark_version, 3600.0)
    assert not any(reclaimed.values())

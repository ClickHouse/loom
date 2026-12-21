"""A branch whose chunk content lives in its repository's store answers the reads of the
chunk table as a branch with rows of its own does, and shares the content rows."""

from __future__ import annotations

import os
from typing import Any

import pytest

from server.code.app.index.ingest_chunks import chunk_row
from server.code.domain.index import repos
from server.code.store.index import CodeRepo, content_store
from server.code.store.index.content_store import write_chunk_rows

ORG = "o-" + os.urandom(4).hex()
STORE = "crs-0123456789abcdef01234567"
STORE2 = "crs-1123456789abcdef01234567"
STORE3 = "crs-2123456789abcdef01234567"
MODEL = "fake-ngram-1024"
IDS = [f"00000000-0000-4000-8000-00000000000{i}" for i in range(1, 5)]


def _row(ns: str, i: int, path: str, start: int, text: str, commit: str = "a" * 40) -> dict:
    return chunk_row(
        ORG,
        ns,
        MODEL,
        path,
        chunk_id=IDS[i],
        scope=f"f{i}",
        kind="function",
        start_line=start,
        end_line=start + 2,
        content=text,
        content_hash=f"{i:064d}",
        context_text=text,
        context_description="",
        context_source="structural",
        lexemes=text,
        symbol_ids=[f"s{i}"],
        doc_lines=[],
        vector=[1.0, 0.0, float(i)] + [0.0] * 3069,
        embed_error="",
        unembedded=False,
        indexed_commit=commit,
    )


@pytest.fixture
async def repo(ch_client: Any, monkeypatch: pytest.MonkeyPatch) -> Any:
    from server.core.ch import get_client

    await get_client().connect()
    monkeypatch.setattr(
        repos,
        "_content_stores",
        {(ORG, "shared"): STORE, (ORG, "shared2"): STORE2, (ORG, "shared3"): STORE3},
    )
    return CodeRepo()


async def _live(repo: Any, ns: str) -> list[tuple]:
    rows = await repo.chunks_for_paths(ORG, ns, MODEL, ["a.py", "b.py"])
    return sorted((r["path"], r["start_line"], r["end_line"], r["content"]) for r in rows)


async def test_a_shared_branch_reads_as_one_with_rows_and_holds_no_chunk_rows(repo: Any) -> None:
    texts = {0: "alpha one", 1: "beta two", 2: "gamma three"}
    paths = {0: "a.py", 1: "a.py", 2: "b.py"}
    await repo.insert_rows(
        "code_chunks", [_row("own", i, paths[i], 1 + i * 5, t) for i, t in texts.items()]
    )
    await write_chunk_rows(
        repo,
        ORG,
        "shared",
        new=[_row("shared", i, paths[i], 1 + i * 5, t) for i, t in texts.items()],
    )

    assert await _live(repo, "shared") == await _live(repo, "own") != []
    ch = repo._ch
    held = await ch.query_one(
        "SELECT countIf(namespace = {s:String}) AS store, countIf(namespace = 'shared') AS own "
        "FROM loom.code_chunks FINAL WHERE org = {o:String} AND tombstoned_at IS NULL",
        {"s": STORE, "o": ORG},
    )
    assert (held["store"], held["own"]) == (3, 0)
    members = await ch.query_one(
        "SELECT count() AS n FROM loom.code_chunk_members FINAL "
        "WHERE org = {o:String} AND namespace = 'shared'",
        {"o": ORG},
    )
    assert members["n"] == 3
    assert await repo.live_chunk_index_for_path(ORG, "shared", "a.py", MODEL) != []


async def test_a_moved_chunk_moves_the_member_row_and_a_gone_one_leaves_the_branch(
    repo: Any,
) -> None:
    first, other = (
        _row("shared2", 0, "a.py", 1, "alpha one"),
        _row("shared2", 1, "a.py", 9, "beta two"),
    )
    await write_chunk_rows(repo, ORG, "shared2", new=[first, other])
    moved = CodeRepo.moved_of("code_chunks", first, start_line=20, end_line=22)
    await write_chunk_rows(repo, ORG, "shared2", moved=[moved])
    assert sorted(r[1:3] for r in await _live(repo, "shared2")) == [(9, 11), (20, 22)]
    store = "SELECT count() AS n FROM loom.code_chunks WHERE org = {o:String} AND namespace = {s:String}"
    assert (await repo._ch.query_one(store, {"o": ORG, "s": STORE2}))["n"] == 2, (
        "a move writes no store row"
    )

    await write_chunk_rows(repo, ORG, "shared2", gone=[CodeRepo.tombstone_of("code_chunks", other)])
    assert [r[3] for r in await _live(repo, "shared2")] == ["alpha one"]
    store_live = store.replace("WHERE", "FINAL WHERE") + " AND tombstoned_at IS NULL"
    assert (await repo._ch.query_one(store_live, {"o": ORG, "s": STORE2}))["n"] == 2, (
        "left to the freeing"
    )


async def test_the_search_legs_of_a_shared_branch_answer_in_its_namespace(repo: Any) -> None:
    rows = [_row("own3", i, "a.py", 1 + i * 5, t) for i, t in enumerate(["alpha one", "beta two"])]
    await repo.insert_rows("code_chunks", rows)
    await write_chunk_rows(repo, ORG, "shared3", new=[{**r, "namespace": "shared3"} for r in rows])
    q = [1.0, 0.0, 1.0] + [0.0] * 3069
    for call in (
        lambda ns: repo.vector_search_chunks(ORG, ns, MODEL, q, pool=5),
        lambda ns: repo.lexical_search_chunks(ORG, ns, MODEL, ["alpha"], [1.0], pool=5),
        lambda ns: repo.grep_chunks(ORG, ns, "beta"),
    ):
        mine, theirs = await call("own3"), await call("shared3")
        assert theirs and [(r["path"], r["start_line"]) for r in theirs] == [
            (r["path"], r["start_line"]) for r in mine
        ]
    assert content_store.chunk_source(ORG, "own3").bind("x", {}) == ("x", {})


async def test_a_pinned_branch_reads_its_rows_as_it_read_the_store(
    repo: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The view written as rows of its own answers as the view did, and the store is not
    needed to read it."""
    from server.code.store.index.rows import version_now

    monkeypatch.setattr(repos, "_content_stores", {(ORG, "shared4"): STORE})
    rows = [_row("shared4", i, "a.py", 1 + 5 * i, t) for i, t in enumerate(["alpha", "beta"])]
    await write_chunk_rows(repo, ORG, "shared4", new=rows)
    before = await _live(repo, "shared4")
    own = (
        "SELECT count() AS n FROM loom.code_chunks WHERE org = {o:String} AND namespace = 'shared4'"
    )
    assert (await repo._ch.query_one(own, {"o": ORG}))["n"] == 0

    assert (
        await content_store.own_chunk_rows(repo, ORG, "shared4", "loom.code_chunks", version_now())
        == 2
    )

    monkeypatch.setattr(repos, "_content_stores", {})
    assert (await repo._ch.query_one(own, {"o": ORG}))["n"] == 2
    assert await _live(repo, "shared4") == before

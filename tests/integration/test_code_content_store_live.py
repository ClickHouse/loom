"""A branch whose chunk content lives in its repository's store answers the reads of the
chunk table as a branch with rows of its own does, and shares the content rows."""

from __future__ import annotations

import os
import re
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


async def chunk_clone(ch: Any, table: str, *, coded: bool) -> None:
    """`table`, a clone of `loom.code_chunks`: with the coded vector column, which a session
    creates only with `enable_quantized_codec` (skipped where the server does not take the
    codec), or with the plain layout."""
    if coded:
        try:
            await ch.execute(
                f"CREATE TABLE IF NOT EXISTS {table} AS loom.code_chunks",
                settings={"enable_quantized_codec": 1},
            )
        except Exception as e:
            if "Quantized" not in str(e):
                raise
            pytest.skip("this server does not take the Quantized codec")
        return
    made = await ch.query_one(
        "SELECT create_table_query AS q FROM system.tables"
        " WHERE database = 'loom' AND name = 'code_chunks'"
    )
    plain = re.sub(r" CODEC\(Quantized\([^)]*\)[^)]*\)", "", made["q"])
    await ch.execute(
        plain.replace("CREATE TABLE loom.code_chunks", f"CREATE TABLE IF NOT EXISTS {table}", 1)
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
    monkeypatch.setattr(repos, "_content_stores", {(ORG, "shared4"): STORE})
    rows = [_row("shared4", i, "a.py", 1 + 5 * i, t) for i, t in enumerate(["alpha", "beta"])]
    await write_chunk_rows(repo, ORG, "shared4", new=rows)
    before = await _live(repo, "shared4")
    own = (
        "SELECT count() AS n FROM loom.code_chunks WHERE org = {o:String} AND namespace = 'shared4'"
    )
    assert (await repo._ch.query_one(own, {"o": ORG}))["n"] == 0

    assert await content_store.own_chunk_rows(repo, ORG, "shared4", "loom.code_chunks", STORE) == 2

    monkeypatch.setattr(repos, "_content_stores", {})
    assert (await repo._ch.query_one(own, {"o": ORG}))["n"] == 2
    assert await _live(repo, "shared4") == before


async def test_a_shared_branchs_stubs_are_the_stores_rows_under_their_own_versions(
    repo: Any,
) -> None:
    """The recovery scan and `loom code backfill --phase embed` read a shared branch's stubs
    in the store, by the store row's version, and write the vector to the store row: the
    member's version must not stand in for it."""
    ns, store = "pending", "crs-" + "a" * 24
    repos._content_stores[(ORG, ns)] = store
    stub = {**_row(ns, 0, "a.py", 1, "zero"), "embedding": [], "embedding_dim": 0}
    await write_chunk_rows(repo, ORG, ns, new=[{**stub, "version": 5}])

    pending = await repo.pending_embed_chunks(ORG, ns, MODEL, 3, 10)
    assert [(r["namespace"], str(r["chunk_id"]), r["version"]) for r in pending] == [
        (store, IDS[0], 5)
    ]

    # the vector lands on the store row, newer than the member's row
    await repo.insert_rows("code_chunks", [{**_row(store, 0, "a.py", 1, "zero"), "version": 7}])
    assert await repo.pending_embed_chunks(ORG, ns, MODEL, 3, 10) == []


async def test_calibration_reads_a_shared_branch_as_one_with_rows_of_its_own(repo: Any) -> None:
    from server.code.store.index.rows import build_row

    texts = {0: "alpha one", 1: "beta two"}
    repos._content_stores[(ORG, "cal-shared")] = "crs-" + "b" * 24
    for ns, write in (("cal-own", False), ("cal-shared", True)):
        rows = [_row(ns, i, "a.py", 1 + i * 5, t) for i, t in texts.items()]
        if write:
            await write_chunk_rows(repo, ORG, ns, new=rows)
        else:
            await repo.insert_rows("code_chunks", rows)
        await repo.insert_rows(
            "code_symbols",
            [
                build_row(
                    "code_symbols",
                    org=ORG,
                    namespace=ns,
                    path="a.py",
                    symbol_id=f"s{i}",
                    name=f"f{i}",
                    kind="function",
                    doc_comment=f"doc {i}",
                    tier="treesitter",
                )
                for i in texts
            ],
        )

    both = ("cal-own", "cal-shared")
    pool = [await repo.calibration_pool(ORG, ns, MODEL, limit=10) for ns in both]
    assert pool[0] == pool[1] and len(pool[0]) == 2
    units = [await repo.calibration_units(ORG, ns, MODEL, limit=10) for ns in both]
    assert units[0] == units[1] and len(units[0]) == 2


async def test_the_twin_command_fills_the_store_of_a_shared_index(
    repo: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    import argparse
    import json
    from unittest.mock import AsyncMock

    from server.cli import code_maintenance
    from server.core.vectors import code_tables
    from server.settings import settings

    ns, store = "twin", "crs-" + "d" * 24
    repos._content_stores[(ORG, ns)] = store
    await write_chunk_rows(repo, ORG, ns, new=[_row(ns, 0, "a.py", 1, "zero")])
    label = f"prefix:3:{MODEL}"
    monkeypatch.setattr(
        settings,
        "code_vector_tables",
        json.dumps({label: {"table": "loom.code_chunks_prefix", "dim": 3}}),
    )
    code_tables.reset()
    monkeypatch.setattr(code_maintenance, "connect_code_plane", AsyncMock())
    monkeypatch.setattr(code_maintenance, "_compact_after_bulk", AsyncMock())
    monkeypatch.setattr(code_maintenance, "_identity", lambda args: (ORG, ns))
    try:
        args = argparse.Namespace(embedding_model=label, all_namespaces=False)
        assert await code_maintenance._vector_twin(args) == 0
        row = await repo._ch.query_one(
            "SELECT count() AS n FROM loom.code_chunks_prefix FINAL WHERE org = {o:String}"
            " AND namespace = {s:String} AND embedding_model = {l:String}",
            {"o": ORG, "s": store, "l": label},
        )
        assert row["n"] == 1
    finally:
        code_tables.reset()


async def test_a_member_row_without_its_store_row_is_retired_with_its_file(
    repo: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A write cut short after the member row: the file's deletion must retire it, or the
    chunk of a deleted file reads again once another branch writes the same content."""
    from server.code.app.index.ingest import tombstone_file

    store = "crs-" + "e" * 24
    for ns in ("unbacked-a", "unbacked-b"):
        monkeypatch.setitem(repos._content_stores, (ORG, ns), store)
    row = _row("unbacked-a", 0, "a.py", 1, "zero")
    await repo.insert_rows("code_chunk_members", [content_store._member_row(row)])
    assert await _live(repo, "unbacked-a") == [], "the join hides it"

    await tombstone_file(repo, ORG, "unbacked-a", path="a.py", embedding_model=MODEL)
    await write_chunk_rows(repo, ORG, "unbacked-b", new=[{**row, "namespace": "unbacked-b"}])

    assert await _live(repo, "unbacked-a") == []
    assert await _live(repo, "unbacked-b") == [("a.py", 1, 3, "zero")]


async def test_a_file_that_still_wants_a_chunk_without_its_store_row_keeps_it_to_write(
    repo: Any,
) -> None:
    ns = "unbacked-c"
    repos._content_stores[(ORG, ns)] = "crs-" + "f" * 24
    row = _row(ns, 1, "a.py", 6, "one")
    await repo.insert_rows("code_chunk_members", [content_store._member_row(row)])
    assert await content_store.retired_member_rows(repo, ORG, ns, "a.py", MODEL, {IDS[1]}) == []
    assert len(await content_store.retired_member_rows(repo, ORG, ns, "a.py", MODEL)) == 1


async def test_a_chunk_another_branch_supplied_after_the_first_read_is_retired_with_its_file(
    repo: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A write cut short after A's member row; the deletion reads A's chunks (the join misses
    it: no store row), then B writes the same chunk, store row included. The member rows are
    read as they stand, so the chunk is retired whichever read B's write fell between."""
    from server.code.app.index.ingest import tombstone_file

    store = "crs-" + "d" * 24
    for ns in ("late-a", "late-b"):
        monkeypatch.setitem(repos._content_stores, (ORG, ns), store)
    row = _row("late-a", 0, "a.py", 1, "zero")
    await repo.insert_rows("code_chunk_members", [content_store._member_row(row)])
    await write_chunk_rows(repo, ORG, "late-b", new=[{**row, "namespace": "late-b"}])

    async def first_read_missed(*_a: Any, **_k: Any) -> list[dict[str, Any]]:
        return []

    monkeypatch.setattr(repo, "live_chunks_for_path", first_read_missed)
    await tombstone_file(repo, ORG, "late-a", path="a.py", embedding_model=MODEL)

    assert await _live(repo, "late-a") == [], "a.py reads back on A after its deletion"
    assert await _live(repo, "late-b") == [("a.py", 1, 3, "zero")]


@pytest.mark.parametrize("finished", [True, False], ids=["finished repair", "interrupted repair"])
async def test_a_repair_that_retires_a_shared_chunk_leaves_its_receipt_once_it_finished(
    repo: Any, monkeypatch: pytest.MonkeyPatch, finished: bool
) -> None:
    """A branch's repair retires the chunk another branch shares: the tombstone is its member
    row, which the branch diff compares with a receipt of `code_chunks` by the member's model
    and chunk id. The head's receipt settles it when the repair finished, and not before."""
    from server.code.store.index.repair_evidence import capture_repair

    store, head = "crs-" + "c" * 24, "a" * 40
    for ns in ("repair-a", "repair-b"):
        monkeypatch.setitem(repos._content_stores, (ORG, ns), store)
    row = _row("repair-a", 0, "a.py", 1, "zero")
    await write_chunk_rows(repo, ORG, "repair-a", new=[row])
    await write_chunk_rows(repo, ORG, "repair-b", new=[{**row, "namespace": "repair-b"}])
    await repo.set_state(ORG, "repair-a", "git_head", head)
    assert not await repo.rows_after_head(ORG, "repair-a", head, "", MODEL)

    with capture_repair(ORG, "repair-a") as retired:
        live = await repo.live_chunks_for_path(ORG, "repair-a", "a.py", MODEL, with_embedding=True)
        await write_chunk_rows(
            repo, ORG, "repair-a", gone=[CodeRepo.tombstone_of("code_chunks", r) for r in live]
        )
    assert {(r.source, r.model, r.row_id) for r in retired} == {("code_chunks", MODEL, IDS[0])}
    assert await repo.rows_after_head(ORG, "repair-a", head, "", MODEL)

    if finished:
        await repo.set_repair_done(ORG, "repair-a", head, retired)
    assert await repo.rows_after_head(ORG, "repair-a", head, "", MODEL) is not finished
    assert await _live(repo, "repair-b") == [("a.py", 1, 3, "zero")]


def _long_function(second: str) -> bytes:
    """A function with a multiline signature, long enough to be cut into several chunks."""
    body = "".join(f"    total += compute_{i}(value) * {i}\n" for i in range(40))
    return (
        f"def long_function(first,\n                  {second},\n                  third):\n"
        f"    total = 0\n{body}    return total\n"
    ).encode()


async def _ids_of(repo: Any, ns: str) -> dict[str, list[str]]:
    """The symbol ids each chunk of `a.py` carries as `ns` reads it, by chunk id."""
    rows = await repo.chunk_query_all(
        ORG,
        ns,
        "SELECT chunk_id, symbol_ids FROM loom.code_chunks FINAL WHERE org = {org:String}"
        " AND namespace = {ns:String} AND path = 'a.py' AND tombstoned_at IS NULL",
        {"org": ORG, "ns": ns},
    )
    return {str(r["chunk_id"]): list(r["symbol_ids"]) for r in rows}


async def test_two_branches_that_share_a_chunk_read_their_own_symbol_ids(
    repo: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The continuation of a long function has one chunk id on both branches and, when the
    signature differs on a line above it, different symbol ids: each branch reads its own,
    and a change of the ids alone writes the member row."""
    from server.code.app.index.ingest import ingest_file

    store = "crs-" + "b" * 24
    for ns in ("ids-a", "ids-b"):
        monkeypatch.setitem(repos._content_stores, (ORG, ns), store)

    async def ingest(ns: str, second: str, sha: str) -> None:
        await ingest_file(
            repo,
            ORG,
            ns,
            path="a.py",
            source=_long_function(second),
            commit_sha=sha * 40,
            embedding_model=MODEL,
            max_chunk_chars=600,
        )

    await ingest("ids-a", "x", "1")
    await ingest("ids-b", "y", "2")
    a, b = await _ids_of(repo, "ids-a"), await _ids_of(repo, "ids-b")
    assert len(a) > 2, "the function is cut into several chunks"
    shared = sorted(set(a) & set(b))
    assert shared, "the continuations of the function are one chunk each in the store"
    assert all(a[i] and b[i] and a[i] != b[i] for i in shared), "the ids differ by signature"

    await ingest("ids-a", "z", "3")  # nothing but the signature of A changes
    changed = await _ids_of(repo, "ids-a")
    assert all(changed[i] != a[i] for i in shared), "the member rows follow the signature"
    assert await _ids_of(repo, "ids-b") == b

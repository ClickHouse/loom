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
from tests.integration.store_writes import write_chunk_rows
from tests.unit.code_fixtures import repo_config

ORG = "o-" + os.urandom(4).hex()
STORE = "crs-0123456789abcdef01234567"
STORE2 = "crs-1123456789abcdef01234567"
STORE3 = "crs-2123456789abcdef01234567"
MODEL = "fake-ngram-1024"
IDS = [f"00000000-0000-4000-8000-00000000000{i}" for i in range(1, 5)]
# A `git_head` marker carries ClickHouse's clock, a chunk row the client's: a test that says a
# row is older or newer than the head writes it with one of these.
BEFORE_HEAD, AFTER_HEAD = 1, 1 << 61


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


def retired_after_head(table: str, live: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The tombstones of `live`, written after any head a test has published."""
    return [{**CodeRepo.tombstone_of(table, r), "version": AFTER_HEAD} for r in live]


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


async def test_chunks_at_one_distance_answer_in_the_order_of_the_branchs_lines(
    repo: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    ns = "shared-ties"
    monkeypatch.setitem(repos._content_stores, (ORG, ns), "crs-" + "7" * 24)
    same = {"embedding": [1.0, 0.0, 1.0] + [0.0] * 3069}
    first, other = (
        {**_row(ns, 0, "a.py", 1, "alpha one"), **same},
        {**_row(ns, 1, "a.py", 9, "beta two"), **same},
    )
    await write_chunk_rows(repo, ORG, ns, new=[first, other])
    moved = CodeRepo.moved_of("code_chunks", first, start_line=20, end_line=22)
    await write_chunk_rows(repo, ORG, ns, moved=[moved])
    keys = [("a.py", first["chunk_id"]), ("a.py", other["chunk_id"])]

    got = await repo.exact_rerank_by_ids(ORG, ns, MODEL, same["embedding"], keys, pool=1)

    assert [r["start_line"] for r in got] == [9], "the line the branch holds, not the store's"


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
        (store, IDS[0], 5 | content_store.WANTED)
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
    # the registry the claim reads again still lists the branch
    monkeypatch.setattr("server.code.app.index.repo_registry.refresh_db_repos", AsyncMock())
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
    from tests.integration.store_writes import tombstone_file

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


@pytest.mark.parametrize("backed", [False, True], ids=["cut short", "whole"])
async def test_a_file_deleted_by_a_host_whose_clock_trails_the_writers_stays_deleted(
    repo: Any, monkeypatch: pytest.MonkeyPatch, backed: bool
) -> None:
    """The retirement is newer than the row it retires, whatever the clock of the host that
    writes it: with or without the store row, the live member row does not win over it."""
    from server.code.store.index import rows as rows_mod
    from tests.integration.store_writes import tombstone_file

    a, b = f"trailing-a-{backed}", f"trailing-b-{backed}"
    store = "crs-" + ("a1" if backed else "a2") * 12
    for ns in (a, b):
        monkeypatch.setitem(repos._content_stores, (ORG, ns), store)
    row = _row(a, 0, "a.py", 1, "zero")
    if backed:
        await write_chunk_rows(repo, ORG, a, new=[row])
    else:
        await repo.insert_rows("code_chunk_members", [content_store._member_row(row)])
    with monkeypatch.context() as trailing:
        trailing.setattr(rows_mod, "version_now", lambda: int(row["version"]) - 1)
        await tombstone_file(repo, ORG, a, path="a.py", embedding_model=MODEL)
    await write_chunk_rows(repo, ORG, b, new=[{**row, "namespace": b}])

    assert await _live(repo, a) == []
    assert await _live(repo, b) == [("a.py", 1, 3, "zero")]


async def test_a_file_that_still_wants_a_chunk_without_its_store_row_keeps_it_to_write(
    repo: Any,
) -> None:
    ns = "unbacked-c"
    repos._content_stores[(ORG, ns)] = "crs-" + "f" * 24
    row = _row(ns, 1, "a.py", 6, "one")
    await repo.insert_rows("code_chunk_members", [content_store._member_row(row)])
    assert await content_store.retired_member_rows(repo, ORG, ns, "a.py", {IDS[1]}) == []
    assert len(await content_store.retired_member_rows(repo, ORG, ns, "a.py")) == 1


async def test_a_chunk_another_branch_supplied_after_the_first_read_is_retired_with_its_file(
    repo: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A write cut short after A's member row; the deletion reads A's chunks (the join misses
    it: no store row), then B writes the same chunk, store row included. The member rows are
    read as they stand, so the chunk is retired whichever read B's write fell between."""
    from tests.integration.store_writes import tombstone_file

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
    row, which the branch diff compares with a receipt of `code_chunks` by the member's model,
    which is none, and chunk id. The head's receipt settles it when the repair finished, and
    not before."""
    from server.code.store.index.repair_evidence import capture_repair

    store, head = "crs-" + os.urandom(12).hex(), "a" * 40
    a, b = f"repair-a-{finished}", f"repair-b-{finished}"
    for ns in (a, b):
        monkeypatch.setitem(repos._content_stores, (ORG, ns), store)
    row = _row(a, 0, "a.py", 1, "zero")
    await write_chunk_rows(repo, ORG, a, new=[row])
    await write_chunk_rows(repo, ORG, b, new=[{**row, "namespace": b}])
    await repo.set_state(ORG, a, "git_head", head)
    assert not await repo.rows_after_head(ORG, a, head, "", MODEL)

    with capture_repair(ORG, a) as retired:
        live = await repo.live_chunks_for_path(ORG, a, "a.py", MODEL, with_embedding=True)
        await write_chunk_rows(repo, ORG, a, gone=retired_after_head("code_chunks", live))
    assert {(r.source, r.model, r.row_id) for r in retired} == {("code_chunks", "", IDS[0])}
    assert await repo.rows_after_head(ORG, a, head, "", MODEL)

    if finished:
        await repo.set_repair_done(ORG, a, head, retired)
    assert await repo.rows_after_head(ORG, a, head, "", MODEL) is not finished
    assert await _live(repo, b) == [("a.py", 1, 3, "zero")]


def _long_function(second: str) -> bytes:
    """A function with a multiline signature, long enough to be cut into several chunks."""
    body = "".join(f"    total += compute_{i}(value) * {i}\n" for i in range(40))
    return (
        f"def long_function(first,\n                  {second},\n                  third):\n"
        f"    total = 0\n{body}    return total\n"
    ).encode()


def _cosine(x: Any, y: Any) -> float:
    dot = sum(p * q for p, q in zip(x, y, strict=True))
    return dot / ((sum(p * p for p in x) ** 0.5) * (sum(q * q for q in y) ** 0.5) or 1.0)


async def _chunks_of(repo: Any, ns: str) -> dict[str, dict[str, Any]]:
    """The chunks of `a.py` as `ns` reads them, by chunk id: symbol ids, the text each was
    embedded from, and its vector."""
    rows = await repo.chunk_query_all(
        ORG,
        ns,
        "SELECT chunk_id, symbol_ids, content, context_text, embedding FROM loom.code_chunks FINAL"
        " WHERE org = {org:String} AND namespace = {ns:String} AND path = 'a.py'"
        " AND tombstoned_at IS NULL",
        {"org": ORG, "ns": ns},
    )
    return {str(r["chunk_id"]): r for r in rows}


async def test_two_branches_whose_signatures_differ_read_their_own_signature_and_vector(
    repo: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The continuation of a long function has the same text on two branches whose signatures
    differ on a line above it: the signature is part of what the chunk embeds, so each branch
    holds its own chunk in the store, reads its own signature and a vector embedded from it.
    A third branch with the first one's signature shares the first one's chunks."""
    from server.embedding.fake import FakeNGramEmbedder
    from server.settings import settings
    from tests.integration.store_writes import ingest_file

    store = "crs-" + "b" * 24
    for ns in ("sig-a", "sig-b", "sig-c"):
        monkeypatch.setitem(repos._content_stores, (ORG, ns), store)
    embedder = FakeNGramEmbedder(dim=settings.embedding_dim)

    async def ingest(ns: str, second: str, sha: str) -> None:
        await ingest_file(
            repo,
            ORG,
            ns,
            path="a.py",
            source=_long_function(second),
            commit_sha=sha * 40,
            embedding_model=MODEL,
            embedder=embedder,
            max_chunk_chars=600,
        )

    await ingest("sig-a", "alpha_arg", "1")
    await ingest("sig-b", "beta_arg", "2")
    await ingest("sig-c", "alpha_arg", "3")
    a, b, c = [await _chunks_of(repo, ns) for ns in ("sig-a", "sig-b", "sig-c")]
    assert len(a) > 2, "the function is cut into several chunks"
    signed_a = [r for r in a.values() if "alpha_arg" in r["context_text"]]
    signed_b = [r for r in b.values() if "beta_arg" in r["context_text"]]
    assert len(signed_a) == len(a) and len(signed_b) == len(b), "each reads its own signature"
    assert not set(a) & set(b), "no chunk of the two is one row of the store"
    other = {r["content"]: r for r in b.values()}
    pairs = [(r, other[r["content"]]) for r in a.values() if r["content"] in other]
    assert pairs, "the continuations have the same text on both branches"
    for mine, theirs in (*pairs, *((y, x) for x, y in pairs)):
        own = _cosine(mine["embedding"], await embedder.embed(mine["context_text"]))
        foreign = _cosine(mine["embedding"], await embedder.embed(theirs["context_text"]))
        assert own > foreign, "its vector is embedded from its own text"
    assert set(c) == set(a), "the same signature and text: the same chunks"


async def test_two_branches_whose_statement_headers_differ_read_their_own_context(
    repo: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The same statement under another `-- Tags:` header on two shared branches: the header is
    in the text a statement is embedded from, so each branch reads its own."""
    from server.settings import settings
    from tests.integration.store_writes import ingest_file

    monkeypatch.setattr(settings, "code_sql_statement_records", True)
    store = "crs-" + "e" * 24
    for ns in ("tags-a", "tags-b"):
        monkeypatch.setitem(repos._content_stores, (ORG, ns), store)
    for ns, tag, sha in (("tags-a", "alpha", "1"), ("tags-b", "beta", "2")):
        await ingest_file(
            repo,
            ORG,
            ns,
            path="a.sql",
            source=f"-- Tags: {tag}\n\nSELECT 1;\n".encode(),
            commit_sha=sha * 40,
            embedding_model=MODEL,
        )

    def context(ns: str) -> Any:
        return repo.chunk_query_all(
            ORG,
            ns,
            "SELECT context_text FROM loom.code_chunks FINAL WHERE org = {org:String}"
            " AND namespace = {ns:String} AND path = 'a.sql' AND tombstoned_at IS NULL",
            {"org": ORG, "ns": ns},
        )

    a, b = await context("tags-a"), await context("tags-b")
    assert a and b
    assert all("alpha" in r["context_text"] and "beta" not in r["context_text"] for r in a)
    assert all("beta" in r["context_text"] and "alpha" not in r["context_text"] for r in b)


async def test_a_stub_never_replaces_a_vector_of_the_same_chunk_whatever_the_order(
    repo: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Two branches buffer the same chunk in rounds of their own, one with a vector and one with
    a newer retryable stub; the rows go in in either order: the store keeps the vector."""
    from server.code.app.index.round_reads import RoundReads
    from server.code.store.index.rows import version_now

    store = "crs-" + "d" * 24
    for ns in ("rank-a", "rank-b"):
        monkeypatch.setitem(repos._content_stores, (ORG, ns), store)

    async def dim() -> int:
        row = await repo._ch.query_one(
            "SELECT embedding_dim AS d FROM loom.code_chunks FINAL WHERE org = {o:String}"
            " AND namespace = {s:String} AND chunk_id = {c:UUID}",
            {"o": ORG, "s": store, "c": IDS[0]},
        )
        return int(row["d"])

    for first, second in (("rank-a", "rank-b"), ("rank-b", "rank-a")):
        await repo._ch.execute(
            "DELETE FROM loom.code_chunks WHERE org = {o:String} AND namespace = {s:String}",
            {"o": ORG, "s": store},
        )
        vector = _row("rank-a", 0, "a.py", 1, "zero")
        stub = {
            **_row("rank-b", 0, "a.py", 1, "zero"),
            "embedding": [],
            "embedding_dim": 0,
            "embed_last_error": "timeout",
            "version": version_now() + 10**9,
        }
        rounds = {
            "rank-a": RoundReads(repo, ORG, "rank-a"),
            "rank-b": RoundReads(repo, ORG, "rank-b"),
        }
        await write_chunk_rows(rounds["rank-a"], ORG, "rank-a", new=[vector])
        await write_chunk_rows(rounds["rank-b"], ORG, "rank-b", new=[stub])
        await rounds[first].flush()
        await rounds[second].flush()
        assert await dim() == 3072, f"flushed {first} then {second}"


async def test_a_retired_chunk_stays_a_repair_evidence_after_its_store_row_is_freed(
    repo: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A single shared branch publishes head A and retires its only chunk; the repair is cut
    short and the store is freed: the member row's tombstone still says the head has rows it does
    not name, and the file still records chunks that are all retired."""
    from server.code.app.index import store_sweep
    from server.code.store.index.repair_evidence import capture_repair
    from server.code.store.index.rows import build_row

    store, head, ns = "crs-" + "7" * 24, "a" * 40, "freed-a"
    monkeypatch.setitem(repos._content_stores, (ORG, ns), store)
    await write_chunk_rows(repo, ORG, ns, new=[_row(ns, 0, "a.py", 1, "zero")])
    await repo.insert_rows(
        "code_files",
        [
            build_row(
                "code_files",
                org=ORG,
                namespace=ns,
                path="a.py",
                chunk_count=1,
                indexed_commit=head,
            )
        ],
    )
    await repo.set_state(ORG, ns, "git_head", head)
    assert not await repo.rows_after_head(ORG, ns, head, "", MODEL)
    with capture_repair(ORG, ns):  # interrupted before set_repair_done
        live = await repo.live_chunks_for_path(ORG, ns, "a.py", MODEL, with_embedding=True)
        await write_chunk_rows(repo, ORG, ns, gone=retired_after_head("code_chunks", live))
    assert await repo.rows_after_head(ORG, ns, head, "", MODEL)
    assert await repo.has_retired_file_chunks(ORG, ns, ("a.py",), MODEL)

    async def no_branches(self: Any) -> list[dict[str, Any]]:
        return []

    monkeypatch.setattr(CodeRepo, "registry_rows", no_branches)
    await store_sweep.free_store(ORG, store)

    assert await repo.rows_after_head(ORG, ns, head, "", MODEL)
    assert await repo.has_retired_file_chunks(ORG, ns, ("a.py",), MODEL)


async def test_the_round_prefetch_and_the_direct_read_move_the_same_chunks_of_a_shared_branch(
    repo: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An unchanged one-function file: the direct read of its chunk index and the round's
    batch read carry the same columns, so neither rewrites a member row that has not moved."""
    from server.code.app.index.round_reads import RoundReads
    from tests.integration.store_writes import ingest_file

    store, ns = "crs-" + "8" * 24, "prefetch-a"
    monkeypatch.setitem(repos._content_stores, (ORG, ns), store)
    source = b"def only(value):\n    return value + 1\n"

    async def ingest(reads: Any) -> int:
        stats = await ingest_file(
            reads,
            ORG,
            ns,
            path="a.py",
            source=source,
            commit_sha="1" * 40,
            embedding_model=MODEL,
            max_chunk_chars=600,
        )
        return stats.chunks_moved

    assert await ingest(repo) == 0
    direct = await ingest(repo)
    async with RoundReads(repo, ORG, ns) as reads:
        await reads.prefetch({"a.py": source}, embedding_model=MODEL)
        batched = await ingest(reads)
    assert (direct, batched) == (0, 0)


class _Counting:
    """An embedder that counts the texts it is sent."""

    model_name = MODEL

    def __init__(self, inner: Any) -> None:
        self.inner = inner
        self.sent: list[str] = []
        self.during: Any = None

    def __getattr__(self, name: str) -> Any:
        return getattr(self.inner, name)

    async def embed_many(self, texts: list[str]) -> list[list[float]]:
        self.sent += texts
        if self.during is not None:
            await self.during()
        return await self.inner.embed_many(texts)


async def _recover(repo: Any, store: str, embedder: Any) -> Any:
    from server.code.workers import embed_recovery as er

    rows = await repo._ch.query_all(
        "SELECT * FROM loom.code_chunks FINAL WHERE org = {o:String} AND namespace = {s:String}"
        " AND embedding_dim = 0 AND tombstoned_at IS NULL",
        {"o": ORG, "s": store},
    )
    result = er.CodeEmbedRecoveryResult()
    call = await er._embed_rows(
        repo,
        "code_chunks",
        rows,
        embedder,
        text_of=lambda r: str(r["content"]),
        max_attempts=3,
        result=result,
        calls=er.OrgCalls(),
        refused=[],
    )
    return call, result


async def test_a_store_row_no_branch_names_is_not_sent_to_the_provider(
    repo: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.embedding.embedder import get_embedder

    store, ns = "crs-" + "1" * 24, "recover-a"
    _branches(monkeypatch, store, ns)
    # a chunk id no other test names: the check for a live member row is the org's
    stub = {
        **_row(ns, 0, "a.py", 1, "deleted text"),
        "chunk_id": "00000000-0000-4000-8000-0000000000a1",
        "embedding": [],
        "embedding_dim": 0,
    }
    await write_chunk_rows(repo, ORG, ns, new=[stub])
    live = await repo.live_member_rows_for_path(ORG, ns, "a.py")
    await write_chunk_rows(
        repo, ORG, ns, gone=[CodeRepo.tombstone_of("code_chunk_members", r) for r in live]
    )
    embedder = _Counting(get_embedder())

    for _scan in range(2):
        call, result = await _recover(repo, store, embedder)
        assert embedder.sent == [], "text nobody names is never sent"
        assert call.embedded == 0 and result.rows_written == 0


async def test_only_a_vector_that_lands_is_counted(
    repo: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.embedding.embedder import get_embedder

    store, ns = "crs-" + "2" * 24, "recover-b"
    _branches(monkeypatch, store, ns)
    stub = {
        **_row(ns, 0, "a.py", 1, "kept text"),
        "chunk_id": "00000000-0000-4000-8000-0000000000a2",
        "embedding": [],
        "embedding_dim": 0,
    }
    await write_chunk_rows(repo, ORG, ns, new=[stub])
    embedder = _Counting(get_embedder())

    async def deleted_meanwhile() -> None:  # the branch drops the chunk while the call is out
        live = await repo.live_member_rows_for_path(ORG, ns, "a.py")
        await write_chunk_rows(
            repo, ORG, ns, gone=[CodeRepo.tombstone_of("code_chunk_members", r) for r in live]
        )

    embedder.during = deleted_meanwhile
    call, result = await _recover(repo, store, embedder)
    assert embedder.sent == ["kept text"]
    assert call.embedded == 0 and result.rows_written == 0, "no vector landed, none is counted"
    row = await repo._ch.query_one(
        "SELECT max(embedding_dim) AS d FROM loom.code_chunks WHERE org = {o:String}"
        " AND namespace = {s:String}",
        {"o": ORG, "s": store},
    )
    assert int(row["d"]) == 0


def _branches(monkeypatch: pytest.MonkeyPatch, store: str, *names: str, erased: str = "") -> None:
    """The registry holds `names` as shared branches of `store`; `erased` is being erased."""
    from server.code.workers import embed_recovery as er

    entries = [repo_config(org=ORG, namespace=n, repo="x/y", content_store=store) for n in names]
    for n in names:
        monkeypatch.setitem(repos._content_stores, (ORG, n), store)
    monkeypatch.setattr(repos, "configured_repos", lambda: entries)

    async def being_erased(_org: str, ns: str) -> bool:
        return ns == erased

    monkeypatch.setattr(er.erasing, "being_erased", being_erased)


def _stub(ns: str, i: int, text: str, id_: str) -> dict:
    return {
        **_row(ns, i, "a.py", 1 + i, text),
        "chunk_id": id_,
        "embedding": [],
        "embedding_dim": 0,
    }


async def test_text_of_a_branch_being_erased_alone_does_not_reach_the_provider(
    repo: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """While A is erased but still has member rows, the store stays in the scan for B; a stub
    only A names is not sent, and one B names too is."""
    from server.embedding.embedder import get_embedder

    store = "crs-" + "3" * 24
    _branches(monkeypatch, store, "erase-a", "erase-b", erased="erase-a")
    only_a = _stub("erase-a", 0, "text of a alone", "00000000-0000-4000-8000-0000000000b1")
    both = _stub("erase-a", 1, "text of both", "00000000-0000-4000-8000-0000000000b2")
    await write_chunk_rows(repo, ORG, "erase-a", new=[only_a, both])
    await write_chunk_rows(repo, ORG, "erase-b", new=[{**both, "namespace": "erase-b"}])
    embedder = _Counting(get_embedder())

    call, result = await _recover(repo, store, embedder)

    assert embedder.sent == ["text of both"]
    assert call.embedded == 1 and result.rows_written == 1
    # The command's page reads the stub again until it leaves it out: it is returned as left.
    assert [r["content"] for r in call.unanswered] == ["text of a alone"]


async def test_a_branch_erased_while_the_call_is_out_is_not_written_for(
    repo: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.embedding.embedder import get_embedder

    store = "crs-" + "4" * 24
    _branches(monkeypatch, store, "late-a")
    await write_chunk_rows(
        repo,
        ORG,
        "late-a",
        new=[_stub("late-a", 0, "text of a alone", "00000000-0000-4000-8000-0000000000b3")],
    )
    embedder = _Counting(get_embedder())

    async def erasure_starts() -> None:
        _branches(monkeypatch, store, "late-a", erased="late-a")

    embedder.during = erasure_starts
    call, result = await _recover(repo, store, embedder)

    assert embedder.sent == ["text of a alone"]
    assert call.embedded == 0 and result.rows_written == 0, "nothing is written for it"


async def test_a_drained_branch_is_republished_while_another_still_embeds(
    repo: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A and B hold different chunks of one store: the vectors written for B make B the branch
    that landed, not A, whose counts and coverage the first pass republishes as drained."""
    from server.code.workers import embed_recovery as er
    from server.embedding.embedder import get_embedder

    store = "crs-" + "5" * 24
    _branches(monkeypatch, store, "drain-a", "drain-b")
    await write_chunk_rows(
        repo, ORG, "drain-a", new=[_row("drain-a", 0, "a.py", 1, "the chunk of a")]
    )
    await write_chunk_rows(
        repo,
        ORG,
        "drain-b",
        new=[_stub("drain-b", 1, "the chunk of b", "00000000-0000-4000-8000-0000000000b4")],
    )
    er._unpublished.clear()
    er._unpublished.update({(ORG, "drain-a"), (ORG, "drain-b")})

    _call, result = await _recover(repo, store, _Counting(get_embedder()))

    assert result.chunks_landed == {(ORG, "drain-b")}
    assert (ORG, "drain-a") not in result.chunks_landed
    er._unpublished.clear()


async def test_nothing_landed_when_the_store_was_held(
    repo: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A store a freeing holds keeps its stubs for the next pass: no vector landed, so no
    branch is marked as having received one."""
    from server.code.app.index import entry_lock
    from server.code.workers import embed_recovery as er
    from server.core import leases
    from server.embedding.embedder import get_embedder

    store = "crs-" + "6" * 24
    _branches(monkeypatch, store, "held-a")
    await write_chunk_rows(
        repo,
        ORG,
        "held-a",
        new=[_stub("held-a", 0, "text held", "00000000-0000-4000-8000-0000000000b5")],
    )
    er._unpublished.clear()
    lease = await entry_lock.take_claim(
        ORG, store, entry_lock.pass_lease_name("code_store", ORG, store)
    )
    try:
        _call, result = await _recover(repo, store, _Counting(get_embedder()))
    finally:
        await leases.release_shielded(lease)

    assert result.chunks_landed == set() and er._unpublished == set()


async def test_a_second_models_campaign_embeds_a_store_chunk_once_and_reaches_a_branch_added_meanwhile(
    repo: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`loom code reembed` runs per branch. It starts on `a`; `b` is added meanwhile and
    indexed under the served model, as any branch is. Each chunk of the store is embedded once
    under the new model, whichever branch's run reaches it first, and both branches read every
    chunk under either model, before the switch and after it."""
    from types import SimpleNamespace

    from server.code.app.index import reembed_model

    store, a, b = "crs-" + "9" * 24, "camp-a", "camp-b"
    _branches(monkeypatch, store, a, b)
    target, sent = "fake-target-model", []

    async def vectors(_embedder: Any, texts: list[str], path: str) -> list[list[float]]:
        sent.extend(texts)
        return [[1.0] + [0.0] * 3071 for _ in texts]

    async def clip(texts: list[str], _embedder: Any) -> list[str]:
        return list(texts)

    monkeypatch.setattr(reembed_model, "document_vectors", vectors)
    monkeypatch.setattr(reembed_model, "clip_for_embedding", clip)

    async def run(ns: str, prefix: str = "") -> Any:
        with content_store.routed(ORG, ns, store):
            return await reembed_model.reembed_namespace(
                repo,
                ORG,
                ns,
                source_model=MODEL,
                embedder=SimpleNamespace(model_name=target),
                path_prefix=prefix,
            )

    async def paths(ns: str, model: str) -> list[str]:
        rows = await repo.chunk_query_all(
            ORG,
            ns,
            "SELECT path FROM loom.code_chunks FINAL WHERE org = {org:String}"
            " AND namespace = {ns:String} AND embedding_model = {model:String}"
            " AND embedding_dim > 0 AND tombstoned_at IS NULL ORDER BY path",
            {"org": ORG, "ns": ns, "model": model},
        )
        return [str(r["path"]) for r in rows]

    one = _row(a, 1, "b.py", 1, "one")
    await write_chunk_rows(repo, ORG, a, new=[_row(a, 0, "a.py", 1, "zero"), one])
    await run(a, "a.py")
    await write_chunk_rows(
        repo, ORG, b, new=[{**one, "namespace": b}, _row(b, 2, "c.py", 1, "two")]
    )
    assert await paths(b, MODEL) == ["b.py", "c.py"], "the added branch reads whole meanwhile"

    await run(a)
    done = await run(b)

    assert sorted(sent) == ["one", "two", "zero"], "each chunk of the store embedded once"
    assert (done.rows_written, done.rows_skipped) == (1, 1)
    for model in (MODEL, target):
        assert await paths(a, model) == ["a.py", "b.py"]
        assert await paths(b, model) == ["b.py", "c.py"]


@pytest.mark.parametrize("excluding_last", [True, False])
async def test_a_store_stub_marked_by_a_branch_that_excludes_it_is_embedded_for_one_that_does_not(
    repo: Any, monkeypatch: pytest.MonkeyPatch, excluding_last: bool
) -> None:
    """`excl` leaves `test_x.py` unembedded and writes the chunk's stub with the marker; `plain`
    names the chunk too and writes its stub without it. Whichever wrote last, the store holds
    the stub `plain` wants embedded: the recovery scan finds it and sends it, and both read the
    vector; a stub only `excl` wrote is not sent."""
    from server.code.domain.extract.lang_reference import UNEMBEDDED_EMBED_EXCLUDE
    from server.code.workers import embed_recovery as er
    from server.embedding.embedder import get_embedder

    store, excl, plain = "crs-" + os.urandom(12).hex(), "excl-a", "plain-b"
    _excluding(monkeypatch, store, excl, plain)

    def marked(ns: str, i: int, path: str, text: str, id_: str) -> dict:
        return {
            **_stub(ns, i, text, id_),
            "path": path,
            "embed_last_error": UNEMBEDDED_EMBED_EXCLUDE,
        }

    both = marked(excl, 0, "pkg/test_x.py", "shared test", "00000000-0000-4000-8000-0000000000b1")
    alone = marked(excl, 1, "pkg/test_y.py", "excl only", "00000000-0000-4000-8000-0000000000b2")
    writes = [
        (plain, [{**both, "namespace": plain, "embed_last_error": ""}]),
        (excl, [both, alone]),
    ]
    for ns, rows in writes if excluding_last else writes[::-1]:
        await write_chunk_rows(repo, ORG, ns, new=rows)

    keys = await repo.pending_embed_keys("code_chunks", [(ORG, store)], MODEL, 3, 10)
    assert {str(k["chunk_id"]) for k in keys} == {both["chunk_id"]}
    embedder = _Counting(get_embedder())
    await er._recover_table(
        "code_chunks",
        [(ORG, store)],
        repo,
        embedder,
        3,
        er.CodeEmbedRecoveryResult(),
        calls=er.OrgCalls(),
        text_of=lambda r: str(r["content"]),
        from_zero=True,
        refused=[],
    )

    assert embedder.sent == ["shared test"]
    for ns in (excl, plain):
        rows = await repo.chunk_query_all(
            ORG,
            ns,
            "SELECT embedding_dim FROM loom.code_chunks FINAL WHERE org = {org:String}"
            " AND namespace = {ns:String} AND path = 'pkg/test_x.py' AND tombstoned_at IS NULL",
            {"org": ORG, "ns": ns},
        )
        assert [int(r["embedding_dim"]) > 0 for r in rows] == [True]


async def _never(_org: str, _ns: str) -> bool:
    return False


async def test_a_second_models_campaign_leaves_what_a_branch_published_settled(
    repo: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The branch publishes a later head after its chunks were written; a re-embed of `a.py`
    under a second model writes that model's rows and leaves the branch's member rows as they
    were, so nothing of the served model reads as written after the head."""
    from types import SimpleNamespace

    from server.code.app.index import reembed_model

    store, a = "crs-" + "8" * 24, "camp-pub"
    _branches(monkeypatch, store, a)

    async def vectors(_embedder: Any, texts: list[str], path: str) -> list[list[float]]:
        return [[1.0] + [0.0] * 3071 for _ in texts]

    async def clip(texts: list[str], _embedder: Any) -> list[str]:
        return list(texts)

    monkeypatch.setattr(reembed_model, "document_vectors", vectors)
    monkeypatch.setattr(reembed_model, "clip_for_embedding", clip)
    rows = [_row(a, 0, "a.py", 1, "zero"), _row(a, 1, "b.py", 1, "one")]
    await write_chunk_rows(repo, ORG, a, new=[{**r, "version": BEFORE_HEAD} for r in rows])
    await repo.set_state(ORG, a, "git_head", "b" * 40)
    assert not await repo.rows_after_head(ORG, a, "b" * 40, "", MODEL)

    with content_store.routed(ORG, a, store):
        await reembed_model.reembed_namespace(
            repo,
            ORG,
            a,
            source_model=MODEL,
            embedder=SimpleNamespace(model_name="fake-target-model"),
            path_prefix="a.py",
        )

    assert not await repo.rows_after_head(ORG, a, "b" * 40, "", MODEL)


def _excluding(monkeypatch: pytest.MonkeyPatch, store: str, excl: str, plain: str) -> None:
    """`excl` and `plain` share `store`; `excl` leaves `test_*.py` unembedded."""
    from server.code.workers import embed_recovery as er

    entries = [
        repo_config(
            org=ORG, namespace=excl, repo="x/y", content_store=store, embed_exclude=("test_*.py",)
        ),
        repo_config(org=ORG, namespace=plain, repo="x/y", content_store=store),
    ]
    for c in entries:
        monkeypatch.setitem(repos._content_stores, (ORG, c.namespace), store)
    monkeypatch.setattr(repos, "configured_repos", lambda: entries)
    monkeypatch.setattr(er.erasing, "being_erased", _never)


def _marked(ns: str, i: int, path: str, text: str, id_: str, marker: str) -> dict:
    return {**_stub(ns, i, text, id_), "path": path, "embed_last_error": marker}


@pytest.mark.parametrize("excluding_last", [True, False])
async def test_every_branch_counts_and_lists_the_store_stub_some_branch_wants_embedded(
    repo: Any, monkeypatch: pytest.MonkeyPatch, excluding_last: bool
) -> None:
    """`excl` wrote the stub of `pkg/test_x.py` with its marker, `plain` without it. Whichever
    wrote last, both count the stub as one to embed and list it: the store holds what `plain`
    wants embedded. A reference fixture is unembedded for both."""
    from server.code.domain.extract.lang_reference import (
        UNEMBEDDED_BY_DESIGN,
        UNEMBEDDED_EMBED_EXCLUDE,
    )

    store, excl, plain = "crs-" + os.urandom(12).hex(), "rules-excl", "rules-plain"
    _excluding(monkeypatch, store, excl, plain)
    test_x = _marked(
        excl, 0, "pkg/test_x.py", "a test", "00000000-0000-4000-8000-0000000000c1",
        UNEMBEDDED_EMBED_EXCLUDE,
    )  # fmt: skip
    fixture = _marked(
        excl, 1, "tests/queries/0_x.reference", "1", "00000000-0000-4000-8000-0000000000c2",
        UNEMBEDDED_BY_DESIGN,
    )  # fmt: skip
    writes = [
        (
            plain,
            [
                {**test_x, "namespace": plain, "embed_last_error": ""},
                {**fixture, "namespace": plain},
            ],
        ),
        (excl, [test_x, fixture]),
    ]
    for ns, rows in writes if excluding_last else writes[::-1]:
        await write_chunk_rows(repo, ORG, ns, new=rows)

    for ns in (plain, excl):
        assert await repo.chunk_embed_coverage(ORG, ns) == (1, 0)
        pending = await repo.pending_embed_chunks(ORG, ns, MODEL, 3, 10)
        assert [r["path"] for r in pending] == ["pkg/test_x.py"]


@pytest.mark.parametrize(("excluded", "one_version"), [(2, True), (8, False)])
async def test_store_stubs_only_an_excluding_branch_wrote_do_not_hold_back_the_stub_after_them(
    repo: Any, monkeypatch: pytest.MonkeyPatch, excluded: int, one_version: bool
) -> None:
    """With one key a page, older stubs only `excl` wrote, of paths it excludes, come before
    `plain`'s `src/a.py`: two under one version, or eight, each its own. A pass that reads from the start sends the eligible stub."""
    from server.code.domain.extract.lang_reference import UNEMBEDDED_EMBED_EXCLUDE
    from server.code.store.index.rows import version_now
    from server.code.workers import embed_recovery as er
    from server.embedding.embedder import get_embedder
    from server.settings import settings

    store = "crs-" + os.urandom(12).hex()
    excl, plain = "page-excl", "page-plain"
    _excluding(monkeypatch, store, excl, plain)
    monkeypatch.setattr(settings, "code_embed_recovery_batch", 1)
    version = version_now()
    for i in range(excluded):
        stub = _marked(
            excl, 0, f"pkg/test_{i}.py", f"excluded {i}", f"00000000-0000-4000-8000-0000000000{i:02d}",
            UNEMBEDDED_EMBED_EXCLUDE,
        )  # fmt: skip
        await write_chunk_rows(
            repo, ORG, excl, new=[{**stub, "version": version} if one_version else stub]
        )
    eligible = _marked(plain, 2, "src/a.py", "eligible", "00000000-0000-4000-8000-0000000000d9", "")
    await write_chunk_rows(
        repo, ORG, plain, new=[{**eligible, "version": version} if one_version else eligible]
    )
    embedder = _Counting(get_embedder())

    for _ in range(3):
        await er._recover_table(
            "code_chunks",
            [(ORG, store)],
            repo,
            embedder,
            3,
            er.CodeEmbedRecoveryResult(),
            calls=er.OrgCalls(),
            text_of=lambda r: str(r["content"]),
            from_zero=True,
            refused=[],
        )
        if embedder.sent:
            break

    assert embedder.sent == ["eligible"]


@pytest.mark.parametrize(
    ("excluding_last", "reembedded"),
    [(True, "excl"), (True, "plain"), (False, "excl"), (False, "plain")],
)
async def test_a_reembed_of_either_branch_embeds_the_stub_the_store_holds(
    repo: Any, monkeypatch: pytest.MonkeyPatch, excluding_last: bool, reembedded: str
) -> None:
    """`excl` and `plain` wrote stubs of the same `pkg/test_x.py` chunk, `excl` with its marker.
    Whichever wrote last, a re-embed of either branch reads the store's stub as `plain` wrote it,
    sends its text, and writes the target model's row with a vector."""
    from types import SimpleNamespace

    from server.code.app.index import reembed_model
    from server.code.domain.extract.lang_reference import UNEMBEDDED_EMBED_EXCLUDE

    store = "crs-" + os.urandom(12).hex()
    excl, plain = "reemb-excl", "reemb-plain"
    _excluding(monkeypatch, store, excl, plain)
    sent: list[str] = []

    async def vectors(_embedder: Any, texts: list[str], path: str) -> list[list[float]]:
        sent.extend(texts)
        return [[1.0] + [0.0] * 3071 for _ in texts]

    async def clip(texts: list[str], _embedder: Any) -> list[str]:
        return list(texts)

    monkeypatch.setattr(reembed_model, "document_vectors", vectors)
    monkeypatch.setattr(reembed_model, "clip_for_embedding", clip)
    test_x = _marked(
        excl, 0, "pkg/test_x.py", "a test", "00000000-0000-4000-8000-0000000000e1",
        UNEMBEDDED_EMBED_EXCLUDE,
    )  # fmt: skip
    writes = [(plain, {**test_x, "namespace": plain, "embed_last_error": ""}), (excl, test_x)]
    for ns, row in writes if excluding_last else writes[::-1]:
        await write_chunk_rows(repo, ORG, ns, new=[row])
    ns = excl if reembedded == "excl" else plain
    target = "fake-target-model"

    with content_store.routed(ORG, ns, store):
        await reembed_model.reembed_namespace(
            repo, ORG, ns, source_model=MODEL, embedder=SimpleNamespace(model_name=target)
        )

    assert sent == ["a test"]
    rows = await repo.chunk_query_all(
        ORG,
        ns,
        "SELECT embedding_dim FROM loom.code_chunks FINAL WHERE org = {org:String}"
        " AND namespace = {ns:String} AND embedding_model = {model:String}"
        " AND tombstoned_at IS NULL",
        {"org": ORG, "ns": ns, "model": target},
    )
    assert [int(r["embedding_dim"]) > 0 for r in rows] == [True]


async def test_a_second_models_row_an_excluding_branch_marked_is_embedded_once_a_sibling_vectors_it(
    repo: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`excl` alone wrote `pkg/test_x.py`, with its marker, and re-embeds into a second model:
    the target row keeps the marker and no vector. `plain` then writes the chunk with a vector
    and is re-embedded: the store's row of the chunk is that vector now, so its text is sent and
    the target row gets a vector."""
    from types import SimpleNamespace

    from server.code.app.index import reembed_model
    from server.code.domain.extract.lang_reference import UNEMBEDDED_EMBED_EXCLUDE

    store = "crs-" + os.urandom(12).hex()
    excl, plain = "reemb2-excl", "reemb2-plain"
    _excluding(monkeypatch, store, excl, plain)
    sent: list[str] = []

    async def vectors(_embedder: Any, texts: list[str], path: str) -> list[list[float]]:
        sent.extend(texts)
        return [[1.0] + [0.0] * 3071 for _ in texts]

    async def clip(texts: list[str], _embedder: Any) -> list[str]:
        return list(texts)

    monkeypatch.setattr(reembed_model, "document_vectors", vectors)
    monkeypatch.setattr(reembed_model, "clip_for_embedding", clip)
    id_ = "00000000-0000-4000-8000-0000000000e2"
    test_x = _marked(excl, 0, "pkg/test_x.py", "a test", id_, UNEMBEDDED_EMBED_EXCLUDE)
    await write_chunk_rows(repo, ORG, excl, new=[test_x])
    target = SimpleNamespace(model_name="fake-target-model")
    with content_store.routed(ORG, excl, store):
        await reembed_model.reembed_namespace(repo, ORG, excl, source_model=MODEL, embedder=target)
    assert sent == []

    vectored = {**_row(plain, 0, "a.py", 1, "a test"), "chunk_id": id_, "path": "pkg/test_x.py"}
    await write_chunk_rows(repo, ORG, plain, new=[vectored])
    with content_store.routed(ORG, plain, store):
        await reembed_model.reembed_namespace(repo, ORG, plain, source_model=MODEL, embedder=target)

    assert sent == ["a test"]
    rows = await repo.chunk_query_all(
        ORG,
        plain,
        "SELECT embedding_dim FROM loom.code_chunks FINAL WHERE org = {org:String}"
        " AND namespace = {ns:String} AND embedding_model = {model:String}"
        " AND tombstoned_at IS NULL",
        {"org": ORG, "ns": plain, "model": target.model_name},
    )
    assert [int(r["embedding_dim"]) > 0 for r in rows] == [True]


async def test_a_stub_in_the_table_the_served_model_is_mapped_to_is_pending(
    repo: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The served model is mapped to a clone of the chunk table: a shared branch's stub written
    there is listed by the worker's read and by the recovery's three. Once it is embedded, the
    counts and the coverage, which read one table, leave nothing for the next recovery scan."""
    import json

    from server.core.vectors import code_tables
    from server.settings import settings

    ns, store = "mapped-pending", "crs-" + os.urandom(12).hex()
    monkeypatch.setitem(repos._content_stores, (ORG, ns), store)
    monkeypatch.setattr(settings, "embedding_dim", 1024)  # the served label is MODEL
    name = f"loom.code_chunks_served_{os.urandom(4).hex()}"
    await chunk_clone(repo._ch, name, coded=False)
    monkeypatch.setattr(
        settings, "code_vector_tables", json.dumps({MODEL: {"table": name, "dim": 0}})
    )
    code_tables.reset()
    try:
        stub = {**_row(ns, 0, "a.py", 1, "zero"), "embedding": [], "embedding_dim": 0}
        await write_chunk_rows(repo, ORG, ns, new=[stub])

        pending = await repo.pending_embed_chunks(ORG, ns, MODEL, 3, 10)
        assert [r["path"] for r in pending] == ["a.py"]
        keys = await repo.pending_embed_keys("code_chunks", [(ORG, store)], MODEL, 3, 10)
        assert [k["path"] for k in keys] == ["a.py"]
        live = await repo.live_stub_keys("code_chunks", MODEL, keys, 3)
        rows = await repo.pending_embed_rows_by_keys("code_chunks", MODEL, live, 3)
        assert [r["path"] for r in rows] == ["a.py"]

        await write_chunk_rows(repo, ORG, ns, new=[_row(ns, 0, "a.py", 1, "zero")])
        assert await repo.pending_embed_chunks(ORG, ns, MODEL, 3, 10) == []
        await repo.refresh_coverage(ORG, ns)
        await repo.refresh_table_counts(ORG, ns)
        assert not await repo.published_chunks_behind(ORG, ns)
    finally:
        code_tables.reset()
        await repo._ch.execute(f"DROP TABLE IF EXISTS {name}")

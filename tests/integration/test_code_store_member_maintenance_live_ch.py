"""`code.calibrate`'s reads and the stub scan read a plain member through its store (real
ClickHouse).

A plain member holds no chunk row of its own: the function chunks it calibrates from and
the stubs it still waits on are the store rows it names. The reads see exactly those, and
none of a sibling's."""

from __future__ import annotations

from collections.abc import AsyncIterator
from typing import Any

import pytest

from server.code.app.index.ingest import ingest_file
from server.code.store.index import content_store
from server.code.store.index.rows import build_row
from server.core.ch import get_client
from tests.integration import _store_world as sw
from tests.integration._resources import unique_org

pytestmark = pytest.mark.asyncio

STUB_PATH = "src/pending.py"
STUB_BODY = b"def pending_helper():\n    return 'pendingnugget'\n"


@pytest.fixture
async def world(ch_client: Any, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[sw.World]:
    client = get_client()
    await client.connect()
    monkeypatch.setattr("server.core.ch.get_client", lambda: client)

    async def eligible(org: str, ns: str) -> bool:
        return True

    previous = content_store.use_eligibility(eligible)
    try:
        yield await sw.build(unique_org("store-maint"), 2)
    finally:
        content_store.use_eligibility(previous)
        sw.reset()


async def test_a_plain_member_calibrates_from_the_function_chunks_it_names(
    world: sw.World,
) -> None:
    """The pool is every live function chunk the member names (the one every member holds
    and its own); a sibling's own function is not in it. Read by the member's own
    namespace the pool is empty, and the namespace is calibrated from the fixed corpus."""
    a, b = world.members
    pool = await world.repo.calibration_pool(world.org, a, world.embedder.model_name, limit=50)
    assert sorted(r["path"] for r in pool) == sorted([sw.SHARED_PATH, sw.own_file(a)[0]])
    assert sw.own_file(b)[0] not in {r["path"] for r in pool}
    assert await sw.own_ids(world, a) == set(), "the member holds no chunk row of its own"


async def test_a_plain_member_s_documented_functions_are_its_calibration_units(
    world: sw.World,
) -> None:
    a, _ = world.members
    model = world.embedder.model_name
    [chunk] = await world.repo.chunk_query_all(
        world.org,
        a,
        "SELECT symbol_ids FROM loom.code_chunks FINAL WHERE org = {org:String}"
        " AND namespace = {ns:String} AND path = {path:String} AND tombstoned_at IS NULL",
        {"org": world.org, "ns": a, "path": sw.SHARED_PATH},
    )
    [symbol_id] = chunk["symbol_ids"]
    await world.repo.insert_rows(
        "code_symbols",
        [
            build_row(
                "code_symbols",
                org=world.org,
                namespace=a,
                tier="treesitter",
                qualified_name="shared.shared_helper",
                symbol_id=symbol_id,
                name="shared_helper",
                kind="function",
                path=sw.SHARED_PATH,
                doc_comment="Return the shared nugget.",
            )
        ],
    )
    units = await world.repo.calibration_units(world.org, a, model, limit=10)
    assert [(u["path"], u["name"], u["doc"]) for u in units] == [
        (sw.SHARED_PATH, "shared_helper", "Return the shared nugget.")
    ]


async def test_a_plain_member_s_stub_scan_finds_the_stubs_of_the_store_rows_it_names(
    world: sw.World,
) -> None:
    """A stub the store holds for the member is pending for it, and for no sibling; the
    member's own partition holds none, so the scan reads the store, not that partition."""
    a, b = world.members
    model = world.embedder.model_name
    await ingest_file(
        world.repo,
        world.org,
        a,
        path=STUB_PATH,
        source=STUB_BODY,
        commit_sha=sw.COMMIT,
        embedding_model=model,
        embedder=None,
    )
    pending = await world.repo.pending_embed_chunks(world.org, a, model, 3, 10)
    assert [r["path"] for r in pending] == [STUB_PATH]
    assert {r["namespace"] for r in pending} == {a}
    assert await world.repo.pending_embed_chunks(world.org, b, model, 3, 10) == []
    assert await sw.own_ids(world, a) == set()


async def test_a_member_keeps_the_doc_lines_a_calibration_reads_corrected_for_it(
    world: sw.World,
) -> None:
    """The store row holds its first writer's `doc_lines`; a member whose parser reports
    other rows for the same chunk id (the chunk id does not see them) holds its own, read
    back through the member and through no sibling, and a re-read finds nothing to move."""
    from server.code.app.index import store_write
    from server.code.app.index.ingest_chunks import ChunkDiff, diff_chunks, rewritten_chunks

    a, b = world.members
    model = world.embedder.model_name
    path = sw.SHARED_PATH
    before = await world.repo.live_chunk_index_for_path(world.org, a, path, model)
    assert before
    cid = str(before[0]["chunk_id"])
    assert list(before[0]["doc_lines"]) != [1, 2]
    diff = ChunkDiff(
        new=[],
        moved={
            cid: {
                "start_line": int(before[0]["start_line"]),
                "end_line": int(before[0]["end_line"]),
                "kind": str(before[0]["kind"]),
                "doc_lines": [1, 2],
                "indexed_commit": sw.COMMIT,
            }
        },
        gone=[],
    )
    moved, _ = await rewritten_chunks(world.repo, world.org, a, path, model, diff)
    await store_write.write_chunk_rows(
        world.repo, world.org, a, path=path, model=model, moved=moved
    )
    mine = await world.repo.live_chunk_index_for_path(world.org, a, path, model)
    assert [list(r["doc_lines"]) for r in mine if str(r["chunk_id"]) == cid] == [[1, 2]]
    theirs = await world.repo.live_chunk_index_for_path(world.org, b, path, model)
    assert [list(r["doc_lines"]) for r in theirs if str(r["chunk_id"]) == cid] != [[1, 2]]
    span = [
        (str(r["chunk_id"]), int(r["start_line"]), int(r["end_line"]), str(r["kind"]), [1, 2])
        for r in mine
        if str(r["chunk_id"]) == cid
    ]
    assert diff_chunks(mine, span, sw.COMMIT).moved == {}


DOC_PATH = "src/documented.py"
DOC_BODY = (
    b"def documented_helper():\n"
    b'    """Return the documented nugget."""\n'
    b"    return 'documentednugget'\n"
)


async def test_a_member_adopting_a_store_chunk_keeps_the_doc_lines_its_parser_reports(
    world: sw.World,
) -> None:
    """The second member to index a file adopts the store's chunk rows; its member rows
    still carry the doc lines it parsed, not an empty list the reads would show over the
    store's."""
    a, b = world.members
    model = world.embedder.model_name
    for ns in (a, b):
        await ingest_file(
            world.repo,
            world.org,
            ns,
            path=DOC_PATH,
            source=DOC_BODY,
            commit_sha=sw.COMMIT,
            embedding_model=model,
            embedder=world.embedder,
        )
    first = await world.repo.live_chunk_index_for_path(world.org, a, DOC_PATH, model)
    assert first and all(list(r["doc_lines"]) for r in first), "the parser reports doc lines"
    second = await world.repo.live_chunk_index_for_path(world.org, b, DOC_PATH, model)
    assert sorted((str(r["chunk_id"]), list(r["doc_lines"])) for r in second) == sorted(
        (str(r["chunk_id"]), list(r["doc_lines"])) for r in first
    )
    assert await sw.own_ids(world, b) == set(), "the second member adopted, it wrote no chunk"

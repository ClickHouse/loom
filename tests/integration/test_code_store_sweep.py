"""Freeing a repository's store: what a branch names stays, what nobody names goes, and a row
written while the freeing runs is kept in either order, whatever the writers' clocks say."""

from __future__ import annotations

import os
from typing import Any

import pytest

from server.code.app.index import store_sweep
from server.code.domain.index import content_stores, repos
from server.code.store.index import CodeRepo, content_store
from tests.integration import test_code_content_store_live as live
from tests.integration.store_writes import write_chunk_rows
from tests.integration.test_code_content_store_live import IDS, MODEL
from tests.unit.code_fixtures import repo_config

ORG = ""  # one org per test: the freeing counts a member row whatever its namespace
STORE = ""
REPO = ""
A = B = ""
REG: list[dict[str, Any]] = []


def _reg(ns: str, store: str) -> dict[str, Any]:
    """A registry row as `CodeRepo.registry_rows` reads it."""
    return {
        "org": ORG,
        "namespace": ns,
        "repo": REPO,
        "active": True,
        "content_store": store,
        "pinned": not store,
        "classification": "standard",
    }


def _row(ns: str, i: int, path: str, start: int, text: str) -> dict[str, Any]:
    return {**live._row(ns, i, path, start, text), "org": ORG}


@pytest.fixture
async def repo(ch_client: Any, monkeypatch: pytest.MonkeyPatch) -> Any:
    from server.core.ch import get_client

    global A, B, STORE, REPO, ORG
    tag = os.urandom(4).hex()
    ORG = f"sweep-{tag}"
    A, B, REPO = f"sweep-a-{tag}", f"sweep-b-{tag}", f"sweep/{tag}"
    STORE = content_stores.store_namespace(ORG, REPO)
    await get_client().connect()
    monkeypatch.setattr(repos, "_content_stores", {(ORG, A): STORE, (ORG, B): STORE})
    global REG
    REG = [_reg(n, STORE) for n in (A, B)]

    async def registry_rows(self: Any) -> list[dict[str, Any]]:
        return REG

    monkeypatch.setattr(CodeRepo, "registry_rows", registry_rows)
    monkeypatch.setattr(
        repos,
        "configured_repos",
        lambda: [repo_config(org=ORG, namespace=n, repo=REPO, content_store=STORE) for n in (A, B)],
    )
    store_sweep._own_since.clear()
    return CodeRepo()


async def _store_ids(repo: Any) -> set[str]:
    rows = await repo._ch.query_all(
        "SELECT chunk_id FROM loom.code_chunks FINAL WHERE org = {o:String} AND namespace = {s:String}",
        {"o": ORG, "s": STORE},
    )
    return {str(r["chunk_id"]) for r in rows}


async def _read(repo: Any, ns: str) -> list[str]:
    rows = await repo.chunks_for_paths(ORG, ns, MODEL, ["a.py"])
    return sorted(r["content"] for r in rows)


async def test_two_branches_name_a_chunk_and_one_goes_the_other_still_answers(repo: Any) -> None:
    c0, c1, c2 = (_row(A, i, "a.py", 1 + 5 * i, t) for i, t in enumerate(["zero", "one", "two"]))
    await write_chunk_rows(repo, ORG, A, new=[c0, c1])
    await write_chunk_rows(repo, ORG, B, new=[{**c1, "namespace": B}, {**c2, "namespace": B}])
    assert await store_sweep.free_store(ORG, STORE) == 0, "every row is named"

    # a no longer holds chunk 0; b goes away altogether
    await write_chunk_rows(repo, ORG, A, gone=[CodeRepo.tombstone_of("code_chunks", c0)])
    await write_chunk_rows(
        repo,
        ORG,
        B,
        gone=[CodeRepo.tombstone_of("code_chunks", {**c, "namespace": B}) for c in (c1, c2)],
    )
    assert await store_sweep.free_store(ORG, STORE) == 2
    assert await _read(repo, A) == ["one"], "chunk one is still a's"
    assert len(await _store_ids(repo)) == 1


async def test_a_row_with_a_far_older_version_has_its_member_row_and_stays(repo: Any) -> None:
    """A writer whose clock is far behind: its store row's version is older than anything the
    freeing could stamp, but its member row was written first and names it."""
    await write_chunk_rows(repo, ORG, A, new=[{**_row(A, 0, "a.py", 1, "zero"), "version": 1}])
    assert await store_sweep.free_store(ORG, STORE) == 0
    assert await _read(repo, A) == ["zero"]


async def test_a_row_with_a_far_newer_version_that_nobody_names_goes(repo: Any) -> None:
    """A writer whose clock is far ahead: nobody names its row, so the freeing takes it, as it
    takes any other."""
    await repo.insert_rows("code_chunks", [{**_row(STORE, 1, "a.py", 1, "one"), "version": 2**62}])
    assert await store_sweep.free_store(ORG, STORE) == 1
    assert not await _store_ids(repo)


async def test_a_row_nobody_names_goes(repo: Any) -> None:
    await repo.insert_rows("code_chunks", [_row(STORE, 2, "a.py", 1, "two")])
    assert await store_sweep.free_store(ORG, STORE) == 1
    assert IDS[2] not in await _store_ids(repo)


async def test_nothing_of_an_erased_branch_is_left_when_nobody_else_names_it(
    repo: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    only, shared = _row(B, 0, "a.py", 1, "only b"), _row(A, 1, "a.py", 1, "both")
    await write_chunk_rows(repo, ORG, B, new=[only, {**shared, "namespace": B}])
    await write_chunk_rows(repo, ORG, A, new=[shared])
    # b is erased: its rows go with its namespace and its registry row is gone
    await repo._ch.execute(
        "DELETE FROM loom.code_chunk_members WHERE org = {o:String} AND namespace = {n:String}",
        {"o": ORG, "n": B},
    )
    monkeypatch.setattr(
        repos, "_registry_repos", [r for r in repos._registry_repos if r.namespace == A]
    )

    assert await store_sweep.free_store(ORG, STORE) == 1
    assert await _read(repo, A) == ["both"]
    assert await _store_ids(repo) == {IDS[1]}


async def test_a_build_that_writes_while_the_store_is_freed_loses_nothing(repo: Any) -> None:
    import asyncio
    import uuid

    ids = [str(uuid.uuid4()) for _ in range(12)]

    async def build() -> None:
        for i, chunk_id in enumerate(ids):
            row = {**_row(A, 0, "a.py", 1 + i, f"text {i}"), "chunk_id": chunk_id}
            await write_chunk_rows(repo, ORG, A, new=[row])
            await asyncio.sleep(0)

    async def free() -> None:
        for _ in range(8):
            await store_sweep.free_store(ORG, STORE)
            await asyncio.sleep(0)

    await asyncio.gather(build(), free())
    assert set(ids) <= await _store_ids(repo)
    assert len(await repo.live_chunk_index_for_path(ORG, A, "a.py", MODEL)) == len(ids)


async def test_a_branch_registered_after_the_registry_was_read_keeps_what_it_wrote(
    repo: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The registry is read, a new shared branch registers and its build writes, and then
    the DELETE runs: the branch is in no list the freeing holds, and its rows stay."""
    late = f"sweep-c-{A[-8:]}"
    monkeypatch.setitem(repos._content_stores, (ORG, late), STORE)
    read = CodeRepo.registry_rows

    async def read_then_register(self: Any) -> list[dict[str, Any]]:
        rows = await read(self)
        await write_chunk_rows(repo, ORG, late, new=[_row(late, 3, "c.py", 1, "three")])
        return rows

    monkeypatch.setattr(CodeRepo, "registry_rows", read_then_register)
    assert await store_sweep.free_store(ORG, STORE) == 0
    assert IDS[3] in await _store_ids(repo)


async def test_a_registry_that_cannot_be_read_frees_nothing(
    repo: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    await repo.insert_rows("code_chunks", [_row(STORE, 2, "a.py", 1, "two")])

    async def unreadable(self: Any) -> list[dict[str, Any]]:
        raise TimeoutError("the registry cannot be read")

    monkeypatch.setattr(CodeRepo, "registry_rows", unreadable)
    with pytest.raises(TimeoutError):
        await store_sweep.free_store(ORG, STORE)
    assert IDS[2] in await _store_ids(repo)


async def test_a_branch_this_process_has_not_heard_of_keeps_its_chunks(repo: Any) -> None:
    """The process's snapshot knows no branch of the store; the registry rows name one."""
    await write_chunk_rows(repo, ORG, A, new=[_row(A, 0, "a.py", 1, "zero")])
    assert await store_sweep.free_store(ORG, STORE) == 0
    assert await _store_ids(repo) == {IDS[0]}


async def test_the_member_rows_of_a_pinned_branch_go_when_this_process_has_read_it_so_for_an_hour(
    repo: Any,
) -> None:
    await write_chunk_rows(repo, ORG, A, new=[_row(A, 0, "a.py", 1, "zero")])
    members = (
        "SELECT count() AS n FROM loom.code_chunk_members FINAL WHERE org = {o:String}"
        " AND namespace = {n:String}"
    )
    # first read as pinned: a process that has not heard of it reads the store through them
    REG[:] = [_reg(A, "")]
    await store_sweep.free_store(ORG, STORE)
    assert (await repo._ch.query_one(members, {"o": ORG, "n": A}))["n"] == 1
    assert await _store_ids(repo) == {IDS[0]}
    # read as pinned an hour ago
    store_sweep._own_since[(ORG, A)] -= 7200
    await store_sweep.free_store(ORG, STORE)
    assert (await repo._ch.query_one(members, {"o": ORG, "n": A}))["n"] == 0
    assert await _store_ids(repo) == set()


async def test_a_chunk_of_two_models_is_read_under_both_and_freed_with_its_member_row(
    repo: Any,
) -> None:
    """A member row names a chunk whatever its model: a branch reads the store's rows of the
    chunk under each model, with one member row, and when it retires the chunk the rows of both
    models go."""
    zero = _row(A, 0, "a.py", 1, "zero")
    await write_chunk_rows(repo, ORG, A, new=[zero, {**zero, "embedding_model": "model-b"}])

    async def models() -> list[str]:
        read = await repo.chunk_query_all(
            ORG,
            A,
            "SELECT embedding_model FROM loom.code_chunks FINAL WHERE org = {org:String} "
            "AND namespace = {ns:String} AND tombstoned_at IS NULL ORDER BY embedding_model",
            {"org": ORG, "ns": A},
        )
        return [str(r["embedding_model"]) for r in read]

    assert await models() == sorted([MODEL, "model-b"])
    members = await repo._ch.query_all(
        "SELECT embedding_model FROM loom.code_chunk_members FINAL WHERE org = {o:String}",
        {"o": ORG},
    )
    assert [r["embedding_model"] for r in members] == [""]
    await write_chunk_rows(repo, ORG, A, gone=[CodeRepo.tombstone_of("code_chunks", zero)])

    assert await models() == []
    assert await store_sweep.free_store(ORG, STORE) == 2
    assert not await _store_ids(repo)


async def test_the_member_rows_of_another_repositorys_pinned_branch_stay(repo: Any) -> None:
    """The freeing holds the lease of one repository's store: it drops the member rows of that
    repository's pinned branches only."""
    other = f"sweep-o-{A[-8:]}"
    REG.append({**_reg(other, ""), "repo": f"other/{A[-8:]}"})
    row = _row(other, 1, "o.py", 1, "other")
    await repo.insert_rows("code_chunk_members", [content_store._member_row(row)])
    store_sweep._own_since[(ORG, other)] = -7200.0
    await store_sweep.free_store(ORG, STORE)
    kept = await repo._ch.query_one(
        "SELECT count() AS n FROM loom.code_chunk_members FINAL WHERE org = {o:String} "
        "AND namespace = {n:String}",
        {"o": ORG, "n": other},
    )
    assert kept["n"] == 1


async def test_the_store_of_a_repository_whose_last_shared_branch_was_pinned_is_swept(
    repo: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """No branch names the store any more, but the registry still lists the repository: the
    daily freeing finds its store and frees what the pinned branch's member rows no longer name."""
    from types import SimpleNamespace

    await write_chunk_rows(repo, ORG, A, new=[_row(A, 0, "a.py", 1, "zero")])
    REG[:] = [_reg(A, "")]
    store_sweep._own_since[(ORG, A)] = -7200.0
    store_sweep._listed_at = -store_sweep._DAY_S
    pinned = SimpleNamespace(org=ORG, repo=REPO, namespace=A, content_store="")
    monkeypatch.setattr(repos, "registry_repos", lambda: [pinned])

    await store_sweep.sweep_when_due()

    assert await _store_ids(repo) == set()


async def test_the_member_rows_of_a_branch_pinned_after_its_store_was_emptied_are_swept(
    repo: Any,
) -> None:
    """The branch's only chunk went and was freed while it shared; then it is pinned. No row
    says there is a store any more, and the retirement it left in its member rows goes."""
    row = _row(A, 0, "a.py", 1, "zero")
    await write_chunk_rows(repo, ORG, A, new=[row])
    await write_chunk_rows(repo, ORG, A, gone=[CodeRepo.tombstone_of("code_chunks", row)])
    await store_sweep.free_store(ORG, STORE)
    assert await _store_ids(repo) == set()
    REG[:] = [_reg(A, "")]
    store_sweep._own_since[(ORG, A)] = -7200.0

    assert await store_sweep.held_stores(repo._ch, ORG) == [(ORG, STORE)]
    await store_sweep.free_org(ORG)

    left = await repo._ch.query_one(
        "SELECT count() AS n FROM loom.code_chunk_members WHERE org = {o:String}", {"o": ORG}
    )
    assert left["n"] == 0
    assert await store_sweep.held_stores(repo._ch, ORG) == []


@pytest.mark.parametrize("coded", [True, False], ids=["coded", "plain"])
async def test_free_org_finds_a_store_whose_rows_sit_in_a_mapped_table(
    repo: Any, monkeypatch: pytest.MonkeyPatch, coded: bool
) -> None:
    """A model mapped to its own table holds its rows there alone: the stores of an org are
    found from every chunk table."""
    import json

    from server.core.vectors import code_tables
    from server.settings import settings

    table = f"loom.code_chunks_routed_sweep_{int(coded)}"
    await live.chunk_clone(repo._ch, table, coded=coded)
    monkeypatch.setattr(
        settings, "code_vector_tables", json.dumps({MODEL: {"table": table, "dim": 0}})
    )
    code_tables.reset()
    try:
        await repo.insert_rows("code_chunks", [_row(STORE, 2, "a.py", 1, "two")])
        assert await store_sweep.free_org(ORG) == 1
    finally:
        code_tables.reset()
        await repo._ch.execute(f"DROP TABLE IF EXISTS {table}")


async def test_a_prefix_twin_of_a_shared_branch_is_read_and_kept_through_its_models_member_rows(
    repo: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A twin's rows carry the twin's label, the branch's member rows no model: the view joins
    them by the chunk id, and the freeing names them the same way."""
    import json

    from server.core.vectors import code_tables
    from server.settings import settings

    label = f"prefix:3:{MODEL}"
    monkeypatch.setattr(
        settings,
        "code_vector_tables",
        json.dumps({label: {"table": "loom.code_chunks_prefix", "dim": 3}}),
    )
    code_tables.reset()
    try:
        await write_chunk_rows(repo, ORG, A, new=[_row(A, 0, "a.py", 1, "zero")])
        read = await repo.chunk_query_all(
            ORG,
            A,
            "SELECT embedding_model FROM loom.code_chunks_prefix FINAL WHERE org = {org:String} "
            "AND namespace = {ns:String} AND tombstoned_at IS NULL",
            {"org": ORG, "ns": A},
        )
        assert [r["embedding_model"] for r in read] == [label]
        assert await store_sweep.free_store(ORG, STORE) == 0, "the member rows name the twin's row"
    finally:
        code_tables.reset()


async def test_an_ordinary_namespace_that_starts_with_crs_is_not_freed_beside_a_real_store(
    repo: Any,
) -> None:
    """Only the full reserved name is a store: a namespace `crs-app` holds live chunks of its
    own, and none of them has a member row."""
    await repo.insert_rows("code_chunks", [_row("crs-app", 0, "a.py", 1, "mine")])
    await repo.insert_rows("code_chunks", [_row(STORE, 2, "a.py", 1, "two")])

    assert await store_sweep.free_org(ORG) == 1, "the store's unnamed row"

    kept = await repo._ch.query_all(
        "SELECT chunk_id FROM loom.code_chunks FINAL WHERE org = {o:String}"
        " AND namespace = 'crs-app'",
        {"o": ORG},
    )
    assert [str(r["chunk_id"]) for r in kept] == [IDS[0]]


@pytest.mark.parametrize("way", ["erasure", "daily sweep"])
async def test_the_store_of_a_removed_repository_is_freed_when_no_member_row_is_left(
    repo: Any, monkeypatch: pytest.MonkeyPatch, way: str
) -> None:
    """The last branch is removed and its first purge leaves the store's rows: no registry row
    lists the repository and no member row names a chunk, and the full reserved name says the
    namespace is a store."""
    await write_chunk_rows(repo, ORG, B, new=[_row(B, 0, "a.py", 1, "only b")])
    await repo._ch.execute(
        "DELETE FROM loom.code_chunk_members WHERE org = {o:String} AND namespace = {n:String}",
        {"o": ORG, "n": B},
    )
    REG[:] = []
    monkeypatch.setattr(repos, "registry_repos", lambda: [])
    assert await _store_ids(repo) == {IDS[0]}

    if way == "erasure":
        assert await store_sweep.free_org(ORG) == 1
    else:
        store_sweep._listed_at = -store_sweep._DAY_S
        await store_sweep.sweep_when_due()

    assert await _store_ids(repo) == set()


async def test_free_org_frees_a_mapped_table_whose_name_is_no_code_table(
    repo: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A model mapped to a table outside the `code_` names, the mapping in place: its store
    rows nobody names are freed there too."""
    import json

    from server.core.vectors import code_tables
    from server.settings import settings

    table = f"loom.alt_chunks_review_{ORG[-8:].replace('-', '_')}"
    await live.chunk_clone(repo._ch, table, coded=False)
    monkeypatch.setattr(
        settings, "code_vector_tables", json.dumps({MODEL: {"table": table, "dim": 0}})
    )
    code_tables.reset()
    try:
        await repo.insert_rows("code_chunks", [_row(STORE, 2, "a.py", 1, "two")])
        held = await repo._ch.query_one(
            f"SELECT count() AS n FROM {table} WHERE org = {{o:String}}", {"o": ORG}
        )
        assert held["n"] == 1
        assert await store_sweep.free_org(ORG) == 1
    finally:
        code_tables.reset()
        await repo._ch.execute(f"DROP TABLE IF EXISTS {table}")


@pytest.mark.parametrize("db", ["loom", "another database"])
async def test_a_pin_copy_in_a_mapped_table_is_purged_with_its_namespace(
    repo: Any, monkeypatch: pytest.MonkeyPatch, db: str
) -> None:
    """A pin copies a branch's chunks into the table its model maps to, whatever its name and
    its database: the purge of the branch's namespace lists that table, so the copy goes with
    the namespace."""
    import json

    from server.code.app.index import retire
    from server.core.vectors import code_tables
    from server.settings import settings

    if db != "loom":
        db = f"alt_{ORG[-8:]}"
        await repo._ch.execute(f"CREATE DATABASE {db}")
    table = f"{db}.alt_chunks_review_{ORG[-8:]}"
    await live.chunk_clone(repo._ch, table, coded=False)
    monkeypatch.setattr(
        settings, "code_vector_tables", json.dumps({MODEL: {"table": table, "dim": 0}})
    )
    code_tables.reset()
    try:
        await write_chunk_rows(repo, ORG, A, new=[_row(A, 0, "a.py", 1, "zero")])
        assert await content_store.own_chunk_rows(repo, ORG, A, table, STORE) == 1
        assert table in await retire.code_tables_keyed_by_namespace(repo._ch)
        assert table in await content_store.store_tables(repo._ch)
    finally:
        code_tables.reset()
        await repo._ch.execute(f"DROP TABLE IF EXISTS {table}")
        if db != "loom":
            await repo._ch.execute(f"DROP DATABASE {db}")


async def test_a_freed_chunk_takes_its_lexical_statistics_with_it(repo: Any) -> None:
    """The insert view fills `code_doc_stats` for each store row with lexemes: a freed chunk's
    row goes with it, and a chunk a branch still names keeps its own."""

    async def stats() -> set[str]:
        rows = await repo._ch.query_all(
            "SELECT chunk_id FROM loom.code_doc_stats FINAL WHERE org = {o:String}"
            " AND namespace = {s:String}",
            {"o": ORG, "s": STORE},
        )
        return {str(r["chunk_id"]) for r in rows}

    kept, gone = (
        {**_row(A, i, "a.py", 1 + 5 * i, t), "lexemes": f"{t} uniqueword"}
        for i, t in enumerate(["zero", "one"])
    )
    await write_chunk_rows(repo, ORG, A, new=[kept, gone])
    assert await stats() == {IDS[0], IDS[1]}
    await write_chunk_rows(repo, ORG, A, gone=[CodeRepo.tombstone_of("code_chunks", gone)])

    assert await store_sweep.free_store(ORG, STORE) == 1
    assert await stats() == {IDS[0]}


async def test_free_org_frees_a_table_the_vector_mapping_no_longer_names(
    repo: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A model indexed into a second table and then unmapped: its store rows are still in that
    table, which the schema lists and the mapping does not."""
    import json

    from server.core.vectors import code_tables
    from server.settings import settings

    table = f"loom.code_chunks_retired_{ORG[-8:].replace('-', '_')}"
    await live.chunk_clone(repo._ch, table, coded=False)
    monkeypatch.setattr(
        settings, "code_vector_tables", json.dumps({MODEL: {"table": table, "dim": 0}})
    )
    code_tables.reset()
    try:
        await repo.insert_rows("code_chunks", [_row(STORE, 2, "a.py", 1, "two")])
        monkeypatch.setattr(settings, "code_vector_tables", "")
        code_tables.reset()
        assert await store_sweep.free_org(ORG) == 1
        left = await repo._ch.query_one(
            f"SELECT count() AS n FROM {table} WHERE org = {{o:String}}", {"o": ORG}
        )
        assert left["n"] == 0
    finally:
        code_tables.reset()
        await repo._ch.execute(f"DROP TABLE IF EXISTS {table}")


@pytest.mark.parametrize("erased", [True, False], ids=["branch erased", "branch kept"])
async def test_a_stub_embedded_across_its_branchs_erasure_is_not_written_back(
    repo: Any, monkeypatch: pytest.MonkeyPatch, erased: bool
) -> None:
    """The recovery pass reads a store's stubs, the provider call is out, and the branch the
    stub belongs to is erased: the vector must not bring the erased chunk back to the store.
    A branch that still names the chunk gets its vector."""
    import asyncio

    from server.code.workers import embed_recovery as rec

    stub = {**_row(A, 0, "a.py", 1, "secret"), "embedding": [], "embedding_dim": 0}
    await write_chunk_rows(repo, ORG, A, new=[stub])
    rows = await repo.pending_embed_chunks(ORG, A, MODEL, 3, 10)
    assert [r["namespace"] for r in rows] == [STORE]

    started, release = asyncio.Event(), asyncio.Event()

    async def group_vectors(
        _repo: Any, _org: Any, _ns: Any, _src: Any, group: Any, *_a: Any
    ) -> Any:
        started.set()
        await release.wait()
        return rec._Staged(group, {i: [1.0, 0.0] + [0.0] * 3070 for i in range(len(group))}, {}, [])

    async def clip(texts: list[str], _embedder: Any) -> list[str]:
        return texts

    monkeypatch.setattr(rec, "_group_vectors", group_vectors)
    monkeypatch.setattr(rec.org_registry, "takes_work", lambda org, refused: True)
    monkeypatch.setattr("server.code.app.index.embed_text.clip_for_embedding", clip)
    call = asyncio.create_task(
        rec._embed_rows(
            repo,
            "code_chunks",
            rows,
            object(),
            text_of=lambda r: str(r["content"]),
            max_attempts=3,
            result=rec.CodeEmbedRecoveryResult(),
            calls=rec.OrgCalls(),
            refused=[],
        )
    )
    await started.wait()
    if erased:  # the branch's member rows leave with its purge, and the freeing runs
        await repo._ch.execute(
            "DELETE FROM loom.code_chunk_members WHERE org = {o:String} AND namespace = {n:String}",
            {"o": ORG, "n": A},
        )
        await store_sweep.free_store(ORG, STORE)
    release.set()
    await call

    row = await repo._ch.query_all(
        "SELECT embedding_dim FROM loom.code_chunks FINAL WHERE org = {o:String}"
        " AND namespace = {s:String}",
        {"o": ORG, "s": STORE},
    )
    assert [r["embedding_dim"] for r in row] == ([] if erased else [3072])


async def test_a_stub_whose_store_is_held_is_given_back_and_not_counted_as_written(
    repo: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A freeing (or a pin) holds the store's lease while the stub is embedded: the vector is
    not written, the call says it embedded nothing and hands the stub back, and the stub is
    still pending, so a caller that reads the page again leaves it out instead of paying for
    its text again."""
    from server.code.app.index.entry_lock import pass_lease
    from server.code.workers import embed_recovery as rec

    stub = {**_row(A, 0, "a.py", 1, "text"), "embedding": [], "embedding_dim": 0}
    await write_chunk_rows(repo, ORG, A, new=[stub])
    rows = await repo.pending_embed_chunks(ORG, A, MODEL, 3, 10)

    async def group_vectors(
        _repo: Any, _org: Any, _ns: Any, _src: Any, group: Any, *_a: Any
    ) -> Any:
        return rec._Staged(group, {i: [1.0, 0.0] + [0.0] * 3070 for i in range(len(group))}, {}, [])

    async def clip(texts: list[str], _embedder: Any) -> list[str]:
        return texts

    monkeypatch.setattr(rec, "_group_vectors", group_vectors)
    monkeypatch.setattr(rec.org_registry, "takes_work", lambda org, refused: True)
    monkeypatch.setattr("server.code.app.index.embed_text.clip_for_embedding", clip)
    result = rec.CodeEmbedRecoveryResult()

    async with pass_lease("code_store", ORG, STORE):
        call = await rec._embed_rows(
            repo,
            "code_chunks",
            rows,
            object(),
            text_of=lambda r: str(r["content"]),
            max_attempts=3,
            result=result,
            calls=rec.OrgCalls(),
            refused=[],
        )

    assert (call.embedded, result.rows_written) == (0, 0)
    assert [str(r["chunk_id"]) for r in call.unanswered] == [IDS[0]]
    assert len(await repo.pending_embed_chunks(ORG, A, MODEL, 3, 10)) == 1


async def _terms(repo: Any) -> set[str]:
    rows = await repo._ch.query_all(
        "SELECT DISTINCT term FROM loom.code_term_freq WHERE org = {o:String}"
        " AND namespace = {s:String}",
        {"o": ORG, "s": STORE},
    )
    return {str(r["term"]) for r in rows}


async def test_a_term_no_chunk_a_branch_names_holds_goes_with_the_freeing(repo: Any) -> None:
    """The insert view keeps a row per term of the store: a term only a freed chunk held goes,
    one a named chunk holds stays."""
    kept, gone = (
        {**_row(A, i, "a.py", 1 + 5 * i, t), "lexemes": f"{t} sharedword {w}"}
        for i, (t, w) in enumerate([("zero", "keptword"), ("one", "uniqueword")])
    )
    await write_chunk_rows(repo, ORG, A, new=[kept, gone])
    assert {"keptword", "uniqueword", "sharedword"} <= await _terms(repo)
    await write_chunk_rows(repo, ORG, A, gone=[CodeRepo.tombstone_of("code_chunks", gone)])

    assert await store_sweep.free_store(ORG, STORE) == 1
    terms = await _terms(repo)
    assert "uniqueword" not in terms and {"keptword", "sharedword"} <= terms


class _Cut:
    """The client of the freeing, cut short at its `n`th DELETE."""

    def __init__(self, ch: Any, n: int) -> None:
        self._ch, self._left = ch, n

    def __getattr__(self, name: str) -> Any:
        return getattr(self._ch, name)

    async def execute(self, sql: str, *a: Any, **k: Any) -> Any:
        if sql.startswith("DELETE"):
            if not self._left:
                raise RuntimeError("cut short")
            self._left -= 1
        return await self._ch.execute(sql, *a, **k)


@pytest.mark.parametrize("cut", [0, 1, 2])
async def test_a_freeing_cut_short_at_any_delete_is_finished_by_the_next(
    repo: Any, monkeypatch: pytest.MonkeyPatch, cut: int
) -> None:
    """The last member row of a one-chunk store is gone. The freeing stops before its first,
    second or third delete; the next finds the store and leaves it without a chunk row, a
    statistics row or a term."""
    global REG
    row = {**_row(A, 0, "a.py", 1, "zero"), "lexemes": "zero lonelyword"}
    await write_chunk_rows(repo, ORG, A, new=[row])
    await write_chunk_rows(repo, ORG, A, gone=[CodeRepo.tombstone_of("code_chunks", row)])
    REG = []

    with pytest.raises(RuntimeError):
        await store_sweep.free_org(ORG, ch=_Cut(repo._ch, cut))
    assert (ORG, STORE) in await store_sweep.held_stores(repo._ch, ORG)
    await store_sweep.free_org(ORG)

    assert await _store_ids(repo) == set()
    assert await _terms(repo) == set()
    left = await repo._ch.query_one(
        "SELECT count() AS n FROM loom.code_doc_stats WHERE org = {o:String}"
        " AND namespace = {s:String}",
        {"o": ORG, "s": STORE},
    )
    assert int(left["n"]) == 0


@pytest.mark.parametrize("cut", [0, 1, 2, 3])
async def test_a_freeing_after_a_pin_cut_short_at_any_delete_leaves_no_member_row(
    repo: Any, cut: int
) -> None:
    """The last branch of the store was pinned an hour ago. Wherever its freeing stops, the next
    ones find the store until its member rows are gone too."""
    row = {**_row(A, 0, "a.py", 1, "zero"), "lexemes": "zero lonelyword"}
    await write_chunk_rows(repo, ORG, A, new=[row])
    REG[:] = [_reg(A, "")]
    await store_sweep.free_store(ORG, STORE)  # read as pinned the first time: nothing goes
    store_sweep._own_since[(ORG, A)] -= 7200

    with pytest.raises(RuntimeError):
        await store_sweep.free_org(ORG, ch=_Cut(repo._ch, cut))
    await store_sweep.free_org(ORG)

    assert await _store_ids(repo) == set() and await _terms(repo) == set()
    left = await repo._ch.query_one(
        "SELECT count() AS n FROM loom.code_chunk_members WHERE org = {o:String}", {"o": ORG}
    )
    assert int(left["n"]) == 0


async def test_an_access_row_lets_go_of_nothing(repo: Any) -> None:
    """A maintainer's access row restricting an operator entry decides nothing of the entry's
    route: the member rows of the entry, which shares, keep what they name."""
    global REG
    await write_chunk_rows(repo, ORG, A, new=[_row(A, 0, "a.py", 1, "zero")])
    REG = [
        {**_reg(A, ""), "pinned": False, "classification": "restricted", "row_kind": "access"},
        _reg(B, STORE),
    ]

    assert await store_sweep.free_store(ORG, STORE) == 0
    assert await _store_ids(repo) == {IDS[0]}
    assert await _read(repo, A) == ["zero"]

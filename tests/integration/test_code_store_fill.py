"""An index with rows of its own is held in its repository's store once the repository has a
shared branch: one comparison in the index's own pass, the index's reads untouched.
Against the live ClickHouse; skips without LOOM_CH_HOST."""

from __future__ import annotations

import hashlib
import os
from typing import Any

import pytest

from server.code.app.index import grants, store_fill, store_sweep
from server.code.app.index.ingest_chunks import chunk_row
from server.code.app.index.pass_budget import PassBudget, pass_budget
from server.code.domain.index import content_stores, repos
from server.code.store.index import CodeRepo, content_store
from server.code.store.index.rows import version_now
from tests.integration.store_writes import write_chunk_rows
from tests.unit.code_fixtures import repo_config

MODEL = "fake-ngram-1024"
REPO = "team/app"


@pytest.fixture
async def env(ch_client: Any, monkeypatch: pytest.MonkeyPatch) -> Any:
    from server.core.ch import get_client

    await get_client().connect()
    org = "fill-" + os.urandom(4).hex()
    store = content_stores.store_namespace(org, REPO)
    own = repo_config(org=org, namespace="own", repo=REPO)
    shared = repo_config(org=org, namespace="shared", repo=REPO, content_store=store)
    entries = [own, shared]
    monkeypatch.setattr(repos, "registry_repos", lambda: entries)
    monkeypatch.setattr(repos, "_content_stores", {(org, "shared"): store})
    monkeypatch.setattr("server.auth.machines.fleet_at", _fleet_through)
    # a wait for the entry's refresh lease is as long as a pass; these tests wait for no one
    monkeypatch.setattr("server.workers.registry.pass_deadline_seconds", lambda _name: 0.3)

    def no_embedder(*_: Any, **__: Any) -> Any:
        raise AssertionError("the comparison embeds nothing")

    monkeypatch.setattr("server.embedding.embedder.get_embedder", no_embedder)
    repo = CodeRepo()
    await repo.set_state(org, "own", "git_head", "a" * 40)
    return repo, org, store, own, entries


async def _fleet_through(*_: Any) -> bool:
    """Every live server reads the shared form: the fleet is not these tests' subject."""
    return True


def _own(
    org: str,
    path: str,
    scope: str,
    text: str,
    *,
    start: int = 1,
    ordinal: int = 0,
    ns: str = "own",
    vec: float = 1.0,
    model: str = MODEL,
    stub: bool = False,
) -> dict[str, Any]:
    digest = hashlib.sha256(text.encode()).hexdigest()
    return chunk_row(
        org,
        ns,
        model,
        path,
        chunk_id=content_stores.chunk_id_in(ns, path, scope, digest, ordinal),
        scope=scope,
        kind="function",
        start_line=start,
        end_line=start + 2,
        content=text,
        content_hash=digest,
        context_text=text,
        context_description="",
        context_source="structural",
        lexemes=text,
        symbol_ids=[],
        doc_lines=[],
        vector=[] if stub else [vec, 0.0, 1.0] + [0.0] * 3069,
        embed_error="",
        unembedded=False,
        indexed_commit="a" * 40,
    )


async def _store_rows(repo: Any, org: str, store: str) -> dict[str, int]:
    rows = await repo._ch.query_all(
        "SELECT content, embedding_dim FROM loom.code_chunks FINAL WHERE org = {o:String}"
        " AND namespace = {s:String} AND tombstoned_at IS NULL",
        {"o": org, "s": store},
    )
    return {str(r["content"]): int(r["embedding_dim"]) for r in rows}


async def _members(repo: Any, org: str, ns: str) -> set[tuple[str, int, int, str]]:
    rows = await repo._ch.query_all(
        "SELECT path, start_line, end_line, kind FROM loom.code_chunk_members FINAL"
        " WHERE org = {o:String} AND namespace = {n:String} AND tombstoned_at IS NULL",
        {"o": org, "n": ns},
    )
    return {(r["path"], r["start_line"], r["end_line"], r["kind"]) for r in rows}


async def _own_live(repo: Any, org: str) -> set[tuple[str, int, int, str]]:
    rows = await repo._ch.query_all(
        "SELECT path, start_line, end_line, kind FROM loom.code_chunks FINAL"
        " WHERE org = {o:String} AND namespace = 'own' AND tombstoned_at IS NULL",
        {"o": org},
    )
    return {(r["path"], r["start_line"], r["end_line"], r["kind"]) for r in rows}


async def test_the_first_shared_branch_finds_the_existing_index_held_in_the_store(env: Any) -> None:
    repo, org, store, own, _entries = env
    await repo.insert_rows(
        "code_chunks",
        [_own(org, "a.py", "f", "alpha"), _own(org, "a.py", "g", "beta", start=5)],
    )

    await store_fill.fill_when_owed(own, repo, pass_budget())

    assert await _store_rows(repo, org, store) == {"alpha": 3072, "beta": 3072}
    assert await _members(repo, org, "own") == await _own_live(repo, org) != set()
    assert await repo.get_state(org, "own", store_fill.MARKER_KEY) != ""


async def test_the_copy_reads_the_index_with_sequential_consistency(
    env: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A row a lagging replica does not have yet would stay behind the marker for good."""
    from tests.integration.test_code_pin import lagging_replica

    repo, org, store, own, _entries = env
    await repo.insert_rows("code_chunks", [_own(org, "a.py", "f", "alpha")])
    with monkeypatch.context() as lagging:
        behind = lagging_replica(lagging)
        await store_fill.fill_when_owed(own, repo, pass_budget())
    assert behind == []
    assert await _store_rows(repo, org, store) == {"alpha": 3072}


async def test_a_commit_that_adds_moves_and_deletes_chunks_follows(env: Any) -> None:
    repo, org, store, own, _entries = env
    alpha, beta = _own(org, "a.py", "f", "alpha"), _own(org, "a.py", "g", "beta", start=5)
    await repo.insert_rows("code_chunks", [alpha, beta])
    await store_fill.fill_when_owed(own, repo, pass_budget())

    moved = {**alpha, "start_line": 11, "end_line": 13, "version": version_now()}
    await repo.insert_rows(
        "code_chunks",
        [
            moved,
            CodeRepo.tombstone_of("code_chunks", beta),
            _own(org, "b.py", "h", "gamma", start=2),
        ],
    )
    await repo.set_state(org, "own", "git_head", "b" * 40)
    await store_fill.fill_when_owed(own, repo, pass_budget())

    assert await _members(repo, org, "own") == await _own_live(repo, org)
    assert set(await _store_rows(repo, org, store)) >= {"alpha", "gamma"}


async def test_a_comparison_stopped_halfway_is_finished_by_the_next_pass(
    env: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, org, store, own, _entries = env
    await repo.insert_rows(
        "code_chunks", [_own(org, f"f{i}.py", "f", f"text {i}", start=1) for i in range(3)]
    )
    monkeypatch.setattr(store_fill, "_FILES", 1)
    page = store_fill._page
    calls = {"n": 0}

    async def stops(*args: Any) -> int:
        calls["n"] += 1
        if calls["n"] == 3:
            raise TimeoutError("killed")
        return await page(*args)

    monkeypatch.setattr(store_fill, "_page", stops)
    await store_fill.fill_when_owed(own, repo, pass_budget())  # never raises
    assert await repo.get_state(org, "own", store_fill.MARKER_KEY) != ""
    assert len(await _members(repo, org, "own")) == 2, "two batches landed"
    batches: list[list[str]] = []

    async def counting(*args: Any) -> int:
        batches.append(args[-1])
        return await page(*args)

    monkeypatch.setattr(store_fill, "_page", counting)
    await store_fill.fill_when_owed(own, repo, pass_budget())
    assert batches == [["f2.py"]], "it goes on from the marker"
    assert await _members(repo, org, "own") == await _own_live(repo, org)
    assert len(await _store_rows(repo, org, store)) == 3


async def test_the_freeing_keeps_what_the_existing_index_names(
    env: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, org, store, own, entries = env
    await repo.insert_rows("code_chunks", [_own(org, "a.py", "f", "alpha")])
    await store_fill.fill_when_owed(own, repo, pass_budget())

    async def registry_rows(self: Any) -> list[dict[str, Any]]:
        return [
            {
                "org": org,
                "namespace": e.namespace,
                "repo": REPO,
                "active": True,
                "content_store": e.content_store,
                "pinned": False,
                "classification": "standard",
            }
            for e in entries
        ]

    monkeypatch.setattr(CodeRepo, "registry_rows", registry_rows)
    store_sweep._own_since.clear()
    store_sweep._own_since[(org, "own")] = -7200.0

    assert await store_sweep.free_store(org, store) == 0
    assert await _store_rows(repo, org, store) == {"alpha": 3072}


async def test_a_chunk_that_repeats_in_its_file_keeps_its_ordinal(env: Any) -> None:
    repo, org, store, own, _entries = env
    await repo.insert_rows(
        "code_chunks",
        [
            _own(org, "a.py", "f", "same", ordinal=0),
            _own(org, "a.py", "f", "same", start=9, ordinal=1),
        ],
    )
    await store_fill.fill_when_owed(own, repo, pass_budget())

    rows = await repo._ch.query_all(
        "SELECT chunk_id FROM loom.code_chunks FINAL WHERE org = {o:String} AND namespace = {s:String}",
        {"o": org, "s": store},
    )
    digest = hashlib.sha256(b"same").hexdigest()
    assert {str(r["chunk_id"]) for r in rows} == {
        content_stores.chunk_id_in(store, "a.py", "f", digest, 0),
        content_stores.chunk_id_in(store, "a.py", "f", digest, 1),
    }
    assert len(await _members(repo, org, "own")) == 2


@pytest.mark.parametrize("how", ["pinned", "restricted", "no shared branch"])
async def test_an_index_that_is_not_held_in_the_store_is_not_filled(env: Any, how: str) -> None:
    repo, org, store, own, entries = env
    await repo.insert_rows("code_chunks", [_own(org, "a.py", "f", "alpha")])
    if how == "pinned":
        own = repo_config(org=org, namespace="own", repo=REPO, pinned=True)
    elif how == "restricted":
        own = repo_config(org=org, namespace="own", repo=REPO, classification="restricted")
    else:
        entries[:] = [own]

    assert store_fill.store_of(own) == ""
    await store_fill.fill_when_owed(own, repo, pass_budget())

    assert await _store_rows(repo, org, store) == {}
    assert await _members(repo, org, "own") == set()


async def test_the_comparison_and_the_shared_branch_give_the_same_chunks_in_either_order(
    env: Any,
) -> None:
    repo, org, store, own, _entries = env
    digest = hashlib.sha256(b"alpha").hexdigest()
    row = _own(org, "a.py", "f", "alpha")
    shared = {
        **row,
        "namespace": "shared",
        "chunk_id": content_stores.chunk_id_in(store, "a.py", "f", digest, 0),
    }
    await repo.insert_rows("code_chunks", [row])
    await write_chunk_rows(repo, org, "shared", new=[shared])  # add_branch first
    await store_fill.fill_when_owed(own, repo, pass_budget())

    rows = await repo._ch.query_all(
        "SELECT chunk_id FROM loom.code_chunks FINAL WHERE org = {o:String} AND namespace = {s:String}",
        {"o": org, "s": store},
    )
    assert [str(r["chunk_id"]) for r in rows] == [
        content_stores.chunk_id_in(store, "a.py", "f", digest, 0)
    ]
    assert await _members(repo, org, "own") == await _members(repo, org, "shared")


async def test_a_copied_chunk_has_the_id_the_shared_branch_gives_it_signature_and_all(
    env: Any,
) -> None:
    """The copy makes a chunk's id in the store as the ingest of a shared branch makes it,
    from the store's name and the chunk's signature: an existing index and a shared branch
    of the same source name the same chunks, and the store holds each once."""
    from tests.integration.store_writes import ingest_file
    from tests.integration.test_code_content_store_live import _long_function

    repo, org, store, own, _entries = env
    for ns in ("own", "shared"):
        await ingest_file(
            repo,
            org,
            ns,
            path="a.py",
            source=_long_function("alpha_arg"),
            commit_sha="1" * 40,
            embedding_model=MODEL,
            max_chunk_chars=600,
        )
    await store_fill.fill_when_owed(own, repo, pass_budget())

    copied = {m[0] for m in await _member_ids(repo, org, "own")}
    written = {m[0] for m in await _member_ids(repo, org, "shared")}
    assert len(written) > 2 and copied == written
    rows = await repo._ch.query_one(
        "SELECT count() AS n FROM loom.code_chunks FINAL WHERE org = {o:String}"
        " AND namespace = {s:String} AND tombstoned_at IS NULL",
        {"o": org, "s": store},
    )
    assert int(rows["n"]) == len(written), "each chunk once"


async def test_an_index_with_other_embedding_exclusions_is_copied_and_its_vector_serves_the_store(
    env: Any,
) -> None:
    """A shared branch leaves `pkg/test_x.py` unembedded, an index with rows of its own embeds
    it. Each branch's exclusions decide what its own ingest embeds: the index is copied, its
    vector wins over the shared branch's stub, and the shared branch reads it, as a branch with
    rows of its own keeps a vector written before a glob was added."""
    from dataclasses import replace

    repo, org, store, own, entries = env
    entries[1] = replace(entries[1], embed_exclude=("test_*.py",))
    digest = hashlib.sha256(b"x").hexdigest()
    excluded = {
        **_own(org, "pkg/test_x.py", "f", "x", stub=True),
        "namespace": "shared",
        "chunk_id": content_stores.chunk_id_in(store, "pkg/test_x.py", "f", digest, 0),
    }
    await write_chunk_rows(repo, org, "shared", new=[excluded])
    await repo.insert_rows("code_chunks", [_own(org, "pkg/test_x.py", "f", "x")])

    await store_fill.fill_when_owed(own, repo, pass_budget())

    assert await _store_rows(repo, org, store) == {"x": 3072}
    assert len(await _members(repo, org, "own")) == 1
    read = await repo.chunk_query_all(
        org,
        "shared",
        "SELECT embedding_dim FROM loom.code_chunks FINAL WHERE org = {org:String}"
        " AND namespace = {ns:String} AND tombstoned_at IS NULL",
        {"org": org, "ns": "shared"},
    )
    assert [int(r["embedding_dim"]) for r in read] == [3072]


async def test_a_row_embedded_with_an_older_signature_leaves_the_shared_branchs_chunks_alone(
    env: Any,
) -> None:
    """An index with rows of its own keeps the continuations of a function whose default changed
    from `third=1` to `third=2`, embedded with the old signature; a shared branch indexes the
    new one. The copy makes a row's id from the signature the row was embedded with, so the
    shared branch keeps reading its own."""
    from tests.integration.store_writes import ingest_file

    repo, org, _store, own, _entries = env
    body = "".join(f"    total += compute_{i}(value) * {i}\n" for i in range(40))

    def source(third: int) -> bytes:
        return (
            f"def long_function(first,\n                  second,\n                  third={third}):\n"
            f"    total = 0\n{body}    return total\n"
        ).encode()

    for ns, third, sha in (("own", 1, "1"), ("own", 2, "2"), ("shared", 2, "3")):
        await ingest_file(
            repo,
            org,
            ns,
            path="a.py",
            source=source(third),
            commit_sha=sha * 40,
            embedding_model=MODEL,
            max_chunk_chars=600,
        )
    await store_fill.fill_when_owed(own, repo, pass_budget())

    rows = await repo.chunk_query_all(
        org,
        "shared",
        "SELECT context_text FROM loom.code_chunks FINAL WHERE org = {org:String}"
        " AND namespace = {ns:String} AND path = 'a.py' AND tombstoned_at IS NULL",
        {"org": org, "ns": "shared"},
    )
    assert len(rows) > 2
    assert all("third=2" in r["context_text"] for r in rows)


async def _member_ids(repo: Any, org: str, ns: str) -> list[tuple[str]]:
    rows = await repo._ch.query_all(
        "SELECT toString(chunk_id) AS id FROM loom.code_chunk_members FINAL"
        " WHERE org = {o:String} AND namespace = {n:String} AND tombstoned_at IS NULL",
        {"o": org, "n": ns},
    )
    return [(str(r["id"]),) for r in rows]


async def test_the_reads_of_the_existing_index_stay_the_statement_it_was_given(env: Any) -> None:
    _repo, org, _store, _own_cfg, _entries = env
    sql, params = "SELECT 1 FROM loom.code_chunks FINAL", {"org": org}
    assert content_store.chunk_source(org, "own").bind(sql, params) == (sql, params)


def _registry_of(monkeypatch: pytest.MonkeyPatch, org: str, own: dict[str, Any]) -> None:
    async def registry_rows(self: Any) -> list[dict[str, Any]]:
        return [
            {
                "org": org,
                "namespace": "own",
                "repo": REPO,
                "active": True,
                "content_store": "",
                "pinned": False,
                "classification": "standard",
                **own,
            }
        ]

    monkeypatch.setattr(CodeRepo, "registry_rows", registry_rows)
    store_sweep._own_since.clear()


async def test_a_pinned_index_lets_go_after_the_hour(
    env: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, org, store, own, _entries = env
    await repo.insert_rows("code_chunks", [_own(org, "a.py", "f", "alpha")])
    await store_fill.fill_when_owed(own, repo, pass_budget())
    _registry_of(monkeypatch, org, {})
    assert await store_sweep.free_store(org, store) == 0

    _registry_of(monkeypatch, org, {"pinned": True})
    await store_sweep.free_store(org, store)  # first read so
    assert await _store_rows(repo, org, store) == {"alpha": 3072}
    store_sweep._own_since[(org, "own")] -= 7200
    await store_sweep.free_store(org, store)
    assert await _store_rows(repo, org, store) == {}


async def test_a_restricted_index_that_is_not_pinned_leaves_the_store_at_once_and_keeps_what_a_shared_branch_names(
    env: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, org, store, own, _entries = env
    await repo.insert_rows(
        "code_chunks", [_own(org, "a.py", "f", "alpha"), _own(org, "a.py", "g", "beta", start=5)]
    )
    await store_fill.fill_when_owed(own, repo, pass_budget())
    await write_chunk_rows(
        repo, org, "shared", new=[_own(org, "a.py", "g", "beta", start=5, ns=store)]
    )
    _registry_of(monkeypatch, org, {"classification": "restricted"})

    await store_sweep.free_store(org, store)  # the first read, no hour

    assert await _store_rows(repo, org, store) == {"beta": 3072}


async def test_nothing_is_compared_while_the_index_rows_are_as_they_were(
    env: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, org, _store, own, _entries = env
    await repo.insert_rows("code_chunks", [_own(org, "a.py", "f", "alpha")])
    await store_fill.fill_when_owed(own, repo, pass_budget())

    async def never(*_: Any) -> None:
        raise AssertionError("a pass with nothing to do claims and writes nothing")

    from server.code.app.index import entry_lock

    monkeypatch.setattr(store_fill, "_page", never)
    monkeypatch.setattr(entry_lock, "take_claim", never)
    await store_fill.fill_when_owed(own, repo, pass_budget())
    assert await repo.get_state(org, "own", store_fill.MARKER_KEY) != ""


async def test_an_index_pinned_since_the_pass_chose_it_is_not_copied(
    env: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The pass's `cfg` is an old view: the registry row read under the store's lease decides."""
    from server.code.app.index import repo_registry as reg

    repo, org, store, own, _entries = env
    await repo.insert_rows("code_chunks", [_own(org, "a.py", "f", "alpha")])
    for live in ({"pinned": 1}, {"classification": "restricted"}):

        async def row(*_: Any, live: dict[str, Any] = live) -> dict[str, Any]:
            return {"org": org, "namespace": "own", **live}

        monkeypatch.setattr(reg, "live_row", row)
        await store_fill.fill_when_owed(own, repo, pass_budget())
        assert await _store_rows(repo, org, store) == {}
        assert await _members(repo, org, "own") == set()


async def test_an_index_being_erased_is_not_compared_and_its_erasure_leaves_nothing(
    env: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.code.app.index import erasing

    repo, org, store, own, _entries = env
    await repo.insert_rows("code_chunks", [_own(org, "a.py", "f", "alpha")])

    async def erased(org: str, namespace: str) -> bool:
        return True

    monkeypatch.setattr(erasing, "being_erased", erased)
    await store_fill.fill_when_owed(own, repo, pass_budget())
    assert await _store_rows(repo, org, store) == {}
    monkeypatch.undo()

    # Compared first, erased after: its purge takes its rows and members, and the freeing the
    # store rows no member names: nothing of it alone is left.
    entries = [own, repo_config(org=org, namespace="shared", repo=REPO, content_store=store)]
    monkeypatch.setattr(repos, "registry_repos", lambda: entries)
    await store_fill.fill_when_owed(own, repo, pass_budget())
    assert await _store_rows(repo, org, store) == {"alpha": 3072}
    for table in ("loom.code_chunks", "loom.code_chunk_members"):
        await repo._ch.execute(
            f"DELETE FROM {table} WHERE org = {{o:String}} AND namespace = 'own'", {"o": org}
        )

    async def registry_rows(self: Any) -> list[dict[str, Any]]:
        return [
            {
                "org": org,
                "namespace": "shared",
                "repo": REPO,
                "active": True,
                "content_store": store,
            }
        ]

    monkeypatch.setattr(CodeRepo, "registry_rows", registry_rows)
    assert await store_sweep.free_org(org) == 1
    assert await _store_rows(repo, org, store) == {}
    assert await _members(repo, org, "own") == set()


async def test_a_chunk_of_another_model_is_copied_apart_from_the_one_the_store_holds(
    env: Any,
) -> None:
    """Two models give a chunk one id. The store holds the chunk embedded for one model; the
    index's row of it for that model has no vector: it must not replace the store's, and the
    other model's row is copied."""
    repo, org, store, own, _entries = env
    held = _own(org, "a.py", "f", "alpha", ns=store)
    await repo.insert_rows("code_chunks", [held])
    await repo.insert_rows(
        "code_chunks",
        [_own(org, "a.py", "f", "alpha", stub=True), _own(org, "a.py", "f", "alpha", model="m2")],
    )

    await store_fill.fill_when_owed(own, repo, pass_budget())

    rows = await repo._ch.query_all(
        "SELECT embedding_model, embedding_dim FROM loom.code_chunks FINAL"
        " WHERE org = {o:String} AND namespace = {s:String} AND tombstoned_at IS NULL",
        {"o": org, "s": store},
    )
    assert {(r["embedding_model"], r["embedding_dim"]) for r in rows} == {
        (MODEL, 3072),
        ("m2", 3072),
    }


async def test_a_chunk_with_no_id_in_the_store_is_counted_and_the_comparison_not_finished(
    env: Any, caplog: pytest.LogCaptureFixture
) -> None:
    import uuid

    repo, org, store, own, _entries = env
    odd = {**_own(org, "a.py", "g", "beta", start=5), "chunk_id": str(uuid.uuid4())}
    await repo.insert_rows("code_chunks", [_own(org, "a.py", "f", "alpha"), odd])

    await store_fill.fill_when_owed(own, repo, pass_budget())

    assert await _store_rows(repo, org, store) == {"alpha": 3072}
    assert "1 chunk(s) have no id in the store" in caplog.text


async def test_an_operation_that_holds_the_claim_keeps_a_copy_from_starting(env: Any) -> None:
    from server.code.app.index.grants import copy_claim

    repo, org, store, own, _entries = env
    await repo.insert_rows("code_chunks", [_own(org, "a.py", "f", "alpha")])

    async with copy_claim(org, "own"):
        await store_fill.fill_when_owed(own, repo, pass_budget())

    assert await _store_rows(repo, org, store) == {}
    await store_fill.fill_when_owed(own, repo, pass_budget())  # the next pass does it
    assert await _store_rows(repo, org, store) == {"alpha": 3072}


async def test_a_second_copy_is_refused_while_a_copy_holds_the_claim_and_accepted_after_it_lapsed(
    env: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    import asyncio

    from server.code.app.index import entry_lock
    from server.core.errors import ValidationError

    _repo, org, _store, _own_cfg, _entries = env
    monkeypatch.setattr(entry_lock, "_MIN_LEASE_TTL_S", 1.0)
    monkeypatch.setattr(entry_lock.settings, "ch_timeout_write_s", 0.0)
    claim = await entry_lock.take_claim(
        org, "own", entry_lock.copy_lease_name(org, "own")
    )  # a copy that is never renewed

    with pytest.raises(ValidationError) as busy:
        async with grants.copy_claim(org, "own"):
            raise AssertionError("the operation must not run")
    assert "being copied" in str(busy.value)

    await asyncio.sleep(1.2)  # the claim lapsed
    async with grants.copy_claim(org, "own"):
        pass
    await claim.release()


async def test_a_pin_is_refused_while_the_branch_refresh_lease_is_held(env: Any) -> None:
    from server.code.app.index import store_pin
    from server.code.app.index.grants import refresh_claim
    from server.core.errors import ValidationError

    repo, org, store, _own_cfg, _entries = env
    cfg = repo_config(org=org, namespace="shared", repo=REPO, content_store=store)
    await repo.set_state(org, "shared", "git_head", "a" * 40)
    async with refresh_claim(org, "shared"):
        with pytest.raises(ValidationError):
            await store_pin.pin(cfg)


async def test_an_erasure_waits_while_the_index_is_claimed(env: Any) -> None:
    from datetime import UTC, datetime

    from server.code.app.index import erasing
    from server.code.app.index.grants import copy_claim

    _repo, org, _store, _own_cfg, _entries = env
    async with copy_claim(org, "own"):
        held = await erasing._holder(org, ["own"], datetime.now(UTC))
    assert "being copied" in held
    assert await erasing._holder(org, ["own"], datetime.now(UTC)) == ""


def _short_claim(monkeypatch: pytest.MonkeyPatch, ttl: float) -> None:
    """A claim of `ttl` seconds: a batch has half of it."""
    from server.code.app.index import entry_lock

    monkeypatch.setattr(entry_lock, "_MIN_LEASE_TTL_S", ttl)
    monkeypatch.setattr(entry_lock.settings, "ch_timeout_write_s", 0.0)


async def _files(repo: Any, org: str, n: int) -> None:
    await repo.insert_rows(
        "code_chunks", [_own(org, f"f{i}.py", "f", f"text {i}", start=1) for i in range(n)]
    )


async def test_a_batch_that_runs_out_goes_on_at_80_percent_of_what_got_done_under_the_same_claim(
    env: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.code.app.index import entry_lock
    from server.code.app.index.entry_lock import EntryLockLost
    from server.core import leases

    repo, org, store, own, _entries = env
    await _files(repo, org, 10)
    monkeypatch.setattr(store_fill, "_FILES", 10)
    monkeypatch.setattr(store_fill, "_GROUP", 1)
    page, next_batch, take = store_fill._page, store_fill._next_batch, entry_lock.take_claim
    sizes: list[tuple[int, str]] = []
    taken: list[Any] = []
    renewals: list[bool] = []
    released: list[Any] = []
    calls = {"n": 0}

    async def sized(repo_: Any, org_: str, ns: str, tables: list[str], marker: int, n: int) -> Any:
        sizes.append((n, str(await repo.get_state(org, "own", store_fill.MARKER_KEY) or "")))
        return await next_batch(repo_, org_, ns, tables, marker, n)

    async def claim(*args: Any, **kwargs: Any) -> Any:
        taken.append(await take(*args, **kwargs))
        renew = taken[-1].renew

        async def counted() -> bool:
            renewals.append(await renew())
            return renewals[-1]

        taken[-1].renew = counted
        return taken[-1]

    release = leases.release_shielded

    async def released_once(lease: Any) -> None:
        released.append(lease)
        await release(lease)

    async def out_at_the_fifth(*args: Any) -> int:
        calls["n"] += 1
        if calls["n"] == 5:  # four files are done
            raise EntryLockLost("code_store_copy:o/n")
        return await page(*args)

    monkeypatch.setattr(store_fill, "_next_batch", sized)
    monkeypatch.setattr(store_fill, "_page", out_at_the_fifth)
    monkeypatch.setattr(entry_lock, "take_claim", claim)
    monkeypatch.setattr(leases, "release_shielded", released_once)

    await store_fill.fill_when_owed(own, repo, pass_budget())

    assert [n for n, _m in sizes][:2] == [10, 3], "80% of the four files that got done"
    assert sizes[1][1] == "", "the marker stayed where it was"
    assert len(taken) == 1 and released == taken, "one claim, held to the end"
    assert renewals == [True] * len(renewals) and len(renewals) >= 2
    assert await _members(repo, org, "own") == await _own_live(repo, org)
    assert len(await _store_rows(repo, org, store)) == 10


async def test_a_claim_is_renewed_after_the_half_of_its_time(
    env: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    import asyncio

    from server.code.app.index import entry_lock

    _repo, org, _store, _own_cfg, _entries = env
    _short_claim(monkeypatch, 3.0)
    claim = await entry_lock.take_claim(org, "own", entry_lock.copy_lease_name(org, "own"))
    await asyncio.sleep(1.6)
    assert not claim.held, "the writes it fences stop"
    assert await claim.renew(), "and it is still ours"
    assert claim.held
    await claim.release()


async def test_a_batch_that_finishes_late_but_in_time_keeps_its_size(
    env: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    import asyncio

    repo, org, store, own, _entries = env
    _short_claim(monkeypatch, 16.0)
    await _files(repo, org, 4)
    monkeypatch.setattr(store_fill, "_FILES", 2)
    monkeypatch.setattr(store_fill, "_GROUP", 1)
    page, next_batch = store_fill._page, store_fill._next_batch
    sizes: list[int] = []

    async def sized(*args: Any) -> Any:
        sizes.append(args[-1])
        return await next_batch(*args)

    async def slow(*args: Any) -> int:
        await asyncio.sleep(2.8)  # a batch of two takes 5.6 s of the 8, and its statements
        return await page(*args)

    monkeypatch.setattr(store_fill, "_next_batch", sized)
    monkeypatch.setattr(store_fill, "_page", slow)

    await store_fill.fill_when_owed(own, repo, pass_budget())

    assert sizes == [2, 2, 2]
    assert len(await _store_rows(repo, org, store)) == 4


async def test_a_refused_renewal_ends_the_copy_for_the_pass(
    env: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.core import leases

    repo, org, store, own, _entries = env
    await _files(repo, org, 2)

    async def refused(self: Any) -> bool:
        return False

    with monkeypatch.context() as refusing:
        refusing.setattr(leases.Lease, "renew", refused)
        await store_fill.fill_when_owed(own, repo, pass_budget())  # never raises

    assert await _store_rows(repo, org, store) == {}
    await store_fill.fill_when_owed(own, repo, pass_budget())
    assert len(await _store_rows(repo, org, store)) == 2


async def test_a_group_that_runs_out_alone_ends_the_copy_for_the_pass(
    env: Any, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    from server.code.app.index.entry_lock import EntryLockLost

    repo, org, store, own, _entries = env
    await _files(repo, org, 2)

    async def never(*_: Any) -> int:
        raise EntryLockLost("code_store_copy:o/n")

    monkeypatch.setattr(store_fill, "_page", never)

    await store_fill.fill_when_owed(own, repo, pass_budget())

    assert "take longer than a batch has" in caplog.text
    assert await _store_rows(repo, org, store) == {}


async def test_the_copy_stops_after_the_batch_the_pass_budget_ran_out_in(
    env: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, org, store, own, _entries = env
    await _files(repo, org, 3)
    monkeypatch.setattr(store_fill, "_FILES", 1)
    spent = PassBudget(started=0.0, stop_after=0.0)

    await store_fill.fill_when_owed(own, repo, spent)
    assert len(await _store_rows(repo, org, store)) == 1, "every pass copies one batch"
    await store_fill.fill_when_owed(own, repo, spent)
    assert len(await _store_rows(repo, org, store)) == 2, "and goes on from the marker"
    await store_fill.fill_when_owed(own, repo, pass_budget())
    assert len(await _store_rows(repo, org, store)) == 3


async def test_the_twins_are_filled_in_the_batch_before_the_marker_moves(
    env: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    import json

    from server.core.vectors import code_tables
    from server.settings import settings

    repo, org, store, own, _entries = env
    label = f"prefix:3:{MODEL}"
    await _files(repo, org, 2)
    monkeypatch.setattr(store_fill, "_FILES", 1)
    seen: list[tuple[str, str]] = []
    fill = store_fill.fill_twin

    async def watching(ch: Any, org_: str, ns: str, label_: str) -> int:
        seen.append((ns, str(await repo.get_state(org, "own", store_fill.MARKER_KEY) or "")))
        return await fill(ch, org_, ns, label_)

    monkeypatch.setattr(store_fill, "fill_twin", watching)
    with monkeypatch.context() as widths:
        widths.setattr(
            settings,
            "code_vector_tables",
            json.dumps({label: {"table": "loom.code_chunks_prefix", "dim": 3}}),
        )
        code_tables.reset()
        try:
            await store_fill.fill_when_owed(own, repo, pass_budget())
            rows = await repo._ch.query_all(
                "SELECT count() AS n FROM loom.code_chunks_prefix FINAL WHERE org = {o:String}"
                " AND namespace = {s:String} AND tombstoned_at IS NULL",
                {"o": org, "s": store},
            )
        finally:
            code_tables.reset()

    assert [ns for ns, _m in seen] == [store, store], "one fill in each batch"
    assert seen[0][1] == "" and seen[1][1] != "", "the marker is behind the fill of its batch"
    assert rows[0]["n"] == 2


async def test_a_second_model_sharing_a_table_with_a_prefix_twin_is_copied(
    env: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    import json

    from server.core.vectors import code_tables
    from server.settings import settings
    from tests.integration.test_code_content_store_live import chunk_clone

    repo, org, store, own, _entries = env
    twin = f"prefix:3:{MODEL}"
    name = f"loom.code_chunks_fillmix_{os.urandom(4).hex()}"
    await chunk_clone(repo._ch, name, coded=False)
    spec = {"table": name, "dim": 3}
    monkeypatch.setattr(settings, "code_vector_tables", json.dumps({"small": spec, twin: spec}))
    code_tables.reset()
    try:
        small = {**_own(org, "a.py", "g", "beta", model="small"), "embedding": [1.0, 0.0, 0.0]}
        small["embedding_dim"] = 3
        await repo.insert_rows("code_chunks", [_own(org, "a.py", "f", "alpha"), small])
        await store_fill.fill_when_owed(own, repo, pass_budget())
        rows = await repo._ch.query_all(
            f"SELECT embedding_model, count() AS n FROM {name} FINAL WHERE org = {{o:String}}"
            " AND namespace = {s:String} AND tombstoned_at IS NULL GROUP BY embedding_model",
            {"o": org, "s": store},
        )
        assert {r["embedding_model"]: r["n"] for r in rows} == {"small": 1, twin: 1}
    finally:
        code_tables.reset()
        await repo._ch.execute(f"DROP TABLE IF EXISTS {name}")


async def test_a_model_whose_mapping_was_removed_is_copied_with_the_others(
    env: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The copy's marker is above every row it read, and the rows in the table of a model that
    is mapped no more are among them: with the mapping back the store has that model too."""
    import json

    from server.core.vectors import code_tables
    from server.settings import settings
    from tests.integration.test_code_content_store_live import chunk_clone

    repo, org, store, own, _entries = env
    table = f"loom.code_chunks_older_{org.replace('-', '_')}"
    await chunk_clone(repo._ch, table, coded=False)

    def mapped(tables: dict[str, Any]) -> None:
        monkeypatch.setattr(settings, "code_vector_tables", json.dumps(tables))
        code_tables.reset()

    try:
        mapped({"older": {"table": table, "dim": 0}})
        await repo.insert_rows("code_chunks", [_own(org, "a.py", "f", "alpha", model="older")])
        mapped({})
        await repo.insert_rows("code_chunks", [_own(org, "a.py", "f", "alpha")])
        await store_fill.fill_when_owed(own, repo, pass_budget())
        assert await _store_rows(repo, org, store) == {"alpha": 3072}

        mapped({"older": {"table": table, "dim": 0}})
        await store_fill.fill_when_owed(own, repo, pass_budget())
        rows = await repo._ch.query_all(
            f"SELECT content FROM {table} FINAL WHERE namespace = {{s:String}}", {"s": store}
        )
        assert [r["content"] for r in rows] == ["alpha"]
    finally:
        mapped({})
        await repo._ch.execute(f"DROP TABLE IF EXISTS {table}")


async def test_a_model_whose_table_only_a_prefix_twin_still_names_is_copied_with_the_others(
    env: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A model and a prefix twin share a table, and the model's mapping goes: its rows there
    are still the index's, and the marker does not pass them. The twin's own rows, filled from
    the others, are not copied and are owed nothing."""
    import json

    from server.core.vectors import code_tables
    from server.settings import settings
    from tests.integration.test_code_content_store_live import chunk_clone

    repo, org, store, own, _entries = env
    twin = f"prefix:3:{MODEL}"
    table = f"loom.code_chunks_shared_{org.replace('-', '_')}"
    await chunk_clone(repo._ch, table, coded=False)
    spec = {"table": table, "dim": 3}

    def mapped(tables: dict[str, Any]) -> None:
        monkeypatch.setattr(settings, "code_vector_tables", json.dumps(tables))
        code_tables.reset()

    async def models() -> dict[str, int]:
        rows = await repo._ch.query_all(
            f"SELECT embedding_model AS m, count() AS n FROM {table} FINAL WHERE org = {{o:String}}"
            " AND namespace = {s:String} AND tombstoned_at IS NULL GROUP BY m",
            {"o": org, "s": store},
        )
        return {str(r["m"]): int(r["n"]) for r in rows}

    try:
        mapped({"small": spec, twin: spec})
        small = {**_own(org, "a.py", "g", "beta", model="small"), "embedding": [1.0, 0.0, 0.0]}
        await repo.insert_rows("code_chunks", [{**small, "embedding_dim": 3}])
        mapped({twin: spec})
        await repo.insert_rows("code_chunks", [_own(org, "a.py", "f", "alpha")])
        await store_fill.fill_when_owed(own, repo, pass_budget())
        assert await models() == {"small": 1, twin: 1}

        marker = await repo.get_state(org, "own", store_fill.MARKER_KEY)
        twin_row = {**small, "embedding_model": twin, "embedding_dim": 3, "version": version_now()}
        await repo.insert_rows("code_chunks", [twin_row])
        await store_fill.fill_when_owed(own, repo, pass_budget())
        assert await repo.get_state(org, "own", store_fill.MARKER_KEY) == marker
    finally:
        mapped({})
        await repo._ch.execute(f"DROP TABLE IF EXISTS {table}")


async def test_an_entry_that_shares_since_the_pass_read_it_is_not_copied(
    env: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The pass's entry was read before its route was decided and names no store. The route
    says it shares, so there is nothing to copy and its member rows are not compared with rows
    of its own it does not have."""
    repo, org, store, own, _entries = env
    monkeypatch.setitem(repos._content_stores, (org, "own"), store)
    row = {**_own(org, "a.py", "f", "alpha"), "namespace": "own"}
    await write_chunk_rows(repo, org, "own", new=[row])
    await repo.insert_rows("code_chunks", [_own(org, "b.py", "g", "beta")])  # a stray own row
    assert own.content_store == ""

    await store_fill.fill_when_owed(own, repo, pass_budget())

    assert {p for p, *_ in await _members(repo, org, "own")} == {"a.py"}


async def test_an_index_restricted_and_widened_again_is_held_in_the_store_again(
    env: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The restriction frees the member rows; the copy marker goes with them, so the next
    pass after the widening copies the index again instead of finding nothing newer."""
    repo, org, store, own, _entries = env
    await repo.insert_rows("code_chunks", [_own(org, "a.py", "f", "alpha")])
    await store_fill.fill_when_owed(own, repo, pass_budget())
    assert await _members(repo, org, "own") != set()
    _registry_of(monkeypatch, org, {"classification": "restricted"})
    await store_sweep.free_store(org, store)
    assert await _members(repo, org, "own") == set()

    _registry_of(monkeypatch, org, {})
    await store_fill.fill_when_owed(own, repo, pass_budget())  # no file was edited

    assert await _members(repo, org, "own") == await _own_live(repo, org) != set()
    assert await _store_rows(repo, org, store) == {"alpha": 3072}


async def test_the_member_row_of_a_copied_chunk_holds_its_symbol_ids_and_follows_them(
    env: Any,
) -> None:
    repo, org, _store, own, _entries = env
    row = {**_own(org, "a.py", "f", "alpha"), "symbol_ids": ["s1"]}
    await repo.insert_rows("code_chunks", [row])
    await store_fill.fill_when_owed(own, repo, pass_budget())

    async def member_ids() -> list[list[str]]:
        rows = await repo._ch.query_all(
            "SELECT symbol_ids FROM loom.code_chunk_members FINAL WHERE org = {o:String}"
            " AND namespace = 'own' AND tombstoned_at IS NULL",
            {"o": org},
        )
        return [list(r["symbol_ids"]) for r in rows]

    assert await member_ids() == [["s1"]]
    await repo.insert_rows("code_chunks", [{**row, "symbol_ids": ["s2"], "version": version_now()}])
    await store_fill.fill_when_owed(own, repo, pass_budget())  # the ids alone changed
    assert await member_ids() == [["s2"]]


async def test_the_marker_is_read_again_under_the_claim(
    env: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A restriction, a freeing and a widening between the marker read and the claim reset the
    marker and drop the member rows: the copy starts from the marker read under the claim."""
    from server.code.app.index import entry_lock

    repo, org, store, own, _entries = env
    await repo.insert_rows("code_chunks", [_own(org, "a.py", "f", "alpha")])
    await store_fill.fill_when_owed(own, repo, pass_budget())
    await repo.insert_rows("code_chunks", [_own(org, "b.py", "g", "beta", start=5)])
    take = entry_lock.take_claim

    async def freed_before_the_claim(org_: str, ns: str, name: str, **kwargs: Any) -> Any:
        await repo.set_state(org, "own", store_fill.MARKER_KEY, "0")
        await repo._ch.execute(
            "DELETE FROM loom.code_chunk_members WHERE org = {o:String} AND namespace = 'own'",
            {"o": org},
        )
        return await take(org_, ns, name, **kwargs)

    monkeypatch.setattr(entry_lock, "take_claim", freed_before_the_claim)
    await store_fill.fill_when_owed(own, repo, pass_budget())
    monkeypatch.setattr(entry_lock, "take_claim", take)

    assert await _members(repo, org, "own") == await _own_live(repo, org)
    assert {p for p, *_ in await _members(repo, org, "own")} == {"a.py", "b.py"}
    assert set(await _store_rows(repo, org, store)) == {"alpha", "beta"}


async def test_a_freeing_leaves_the_branch_a_copy_holds_alone(
    env: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The freeing writes the marker and the member rows of a branch the registry says lets go
    of the store: it takes the branch's claim first, as a copy does."""
    from server.code.app.index.grants import copy_claim

    repo, org, store, own, _entries = env
    await repo.insert_rows("code_chunks", [_own(org, "a.py", "f", "alpha")])
    await store_fill.fill_when_owed(own, repo, pass_budget())
    marker = await repo.get_state(org, "own", store_fill.MARKER_KEY)
    _registry_of(monkeypatch, org, {"classification": "restricted"})

    async with copy_claim(org, "own"):
        await store_sweep.free_store(org, store)
    assert await _members(repo, org, "own") != set()
    assert await repo.get_state(org, "own", store_fill.MARKER_KEY) == marker

    await store_sweep.free_store(org, store)
    assert await _members(repo, org, "own") == set()
    assert await repo.get_state(org, "own", store_fill.MARKER_KEY) == "0"


async def test_a_branch_widened_since_the_freeing_chose_it_keeps_what_it_names(
    env: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The registry is read again under the branch's claim: a widening between the two reads
    leaves its member rows counting, and the store rows only they name."""
    repo, org, store, own, _entries = env
    await repo.insert_rows("code_chunks", [_own(org, "a.py", "f", "alpha")])
    await store_fill.fill_when_owed(own, repo, pass_budget())
    row = {
        "org": org,
        "namespace": "own",
        "repo": REPO,
        "active": True,
        "content_store": "",
        "pinned": False,
    }
    reads = iter([{**row, "classification": "restricted"}])

    async def registry_rows(self: Any) -> list[dict[str, Any]]:
        return [next(reads, {**row, "classification": "standard"})]

    monkeypatch.setattr(CodeRepo, "registry_rows", registry_rows)

    await store_sweep.free_store(org, store)

    assert await _members(repo, org, "own") != set()
    assert await _store_rows(repo, org, store) == {"alpha": 3072}


def _worker_pass(monkeypatch: pytest.MonkeyPatch, entries: list[Any]) -> list[str]:
    """`ingest_pass._run` over `entries` with a ClickHouse worker's wiring; the namespaces
    whose commits it indexes (`_run_repo`), in order."""
    from server.code.app.index import ingest_pass, repo_registry
    from server.core import org_registry

    ran: list[str] = []

    async def run_repo(cfg: Any, *_: Any) -> None:
        ran.append(cfg.namespace)

    async def nothing(*_: Any, **__: Any) -> Any:
        return []

    async def no_refusal() -> Any:
        return None

    async def same(repos_: list[Any], **__: Any) -> list[Any]:
        return repos_

    async def never(*_: Any) -> bool:
        return False

    monkeypatch.setattr(ingest_pass, "_run_repo", run_repo)
    monkeypatch.setattr(ingest_pass, "prefetch_mirrors", nothing)
    monkeypatch.setattr(ingest_pass.customer, "switched_off", never)
    monkeypatch.setattr(ingest_pass.erasing, "being_erased", never)
    monkeypatch.setattr(ingest_pass, "selected_repos", lambda *_: list(entries))
    monkeypatch.setattr(ingest_pass, "_inactive_namespaces", lambda: _async(set()))
    monkeypatch.setattr(ingest_pass, "_without_indexed_elsewhere", same)
    monkeypatch.setattr(ingest_pass, "_without_unsandboxed", lambda repos_, _r: repos_)
    monkeypatch.setattr(ingest_pass.shards, "owned", same)
    monkeypatch.setattr(ingest_pass.pg, "enabled", lambda: False)
    monkeypatch.setattr(repo_registry, "refresh_db_repos", nothing)
    monkeypatch.setattr(org_registry, "work_refused", no_refusal)
    monkeypatch.setattr(org_registry, "taken", lambda repos_, *_: repos_)
    monkeypatch.setattr("server.code.app.index.maintainers.sync_restricted_page_branches", nothing)
    return ran


async def _async(value: Any) -> Any:
    return value


async def _nothing(*_: Any, **__: Any) -> None:
    return None


async def test_a_worker_pass_does_not_serve_a_shared_branch_a_pin_holds(
    env: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A ClickHouse worker pass holds no refresh lease: it takes the one a pin waits for, and a
    branch whose lease is held waits for the next pass."""
    from server.code.app.index import ingest_pass
    from server.code.app.index.grants import refresh_claim
    from server.code.app.index.pass_budget import CodeIngestResult

    _repo, org, _store, own, entries = env
    ran = _worker_pass(monkeypatch, entries)

    async with refresh_claim(org, "shared"):  # the pin's hold
        await ingest_pass._run(CodeIngestResult())
    assert ran == ["own"]
    await ingest_pass._run(CodeIngestResult())

    assert ran == ["own", "own", "shared"]


async def test_a_worker_pass_holds_the_claim_of_the_branch_it_serves_and_no_other(
    env: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """While the pass indexes one entry of the store, a pin, a removal or a restriction of
    another entry of the pass is not refused, and the entry it serves refuses them: a shared
    branch, and an index with rows of its own the pass copies into the store."""
    from server.code.app.index import ingest_pass
    from server.code.app.index.grants import refresh_claim
    from server.code.app.index.pass_budget import CodeIngestResult
    from server.code.app.ingest import refresh_lease_name
    from server.core import leases
    from server.core.errors import ValidationError

    _repo, org, store, own, entries = env
    other = repo_config(org=org, namespace="shared2", repo=REPO, content_store=store)
    monkeypatch.setitem(repos._content_stores, (org, "shared2"), store)
    ran = _worker_pass(monkeypatch, [*entries, other])
    during: list[tuple[str, bool]] = []
    run_repo = ingest_pass._run_repo

    async def serving(cfg: Any, *args: Any) -> None:
        mine = await leases.has_live_holder(refresh_lease_name(org, cfg.namespace))
        during.append((cfg.namespace, mine))
        for ns in ("own", "shared", "shared2"):
            if ns == cfg.namespace:
                with pytest.raises(ValidationError):  # the branch being served is held
                    async with refresh_claim(org, ns):
                        raise AssertionError("refused")
            else:  # another shared branch of the pass is not
                async with refresh_claim(org, ns):
                    pass
        await run_repo(cfg, *args)

    monkeypatch.setattr(ingest_pass, "_run_repo", serving)
    await ingest_pass._run(CodeIngestResult())

    assert ran == ["own", "shared", "shared2"]
    assert during == [("own", True), ("shared", True), ("shared2", True)]
    for ns in ("own", "shared", "shared2"):
        assert not await leases.has_live_holder(refresh_lease_name(org, ns)), "given up after"


async def test_a_pin_or_a_restriction_of_an_index_the_pass_copies_is_refused_busy(
    env: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A ClickHouse worker pass copies an index with rows of its own into its repository's
    store under the index's refresh lease, so a pin of the index, or a restriction, which take
    that lease, are refused busy while the copy runs, and nothing of theirs is written."""
    from server.code.app.index import history_bound, ingest_pass, tier_lags
    from server.code.app.index.pass_budget import CodeIngestResult, RepoPass
    from server.code.app.ingest import refresh_lease_name
    from server.core import leases
    from server.core.errors import ValidationError

    repo, org, store, own, entries = env
    await repo.insert_rows("code_chunks", [_own(org, "a.py", "f", "alpha")])
    ran = _worker_pass(monkeypatch, entries)
    during: list[bool] = []

    async def plan(cfg: Any, *_: Any) -> Any:
        ran.append(cfg.namespace)
        if cfg.namespace != "own":
            return None
        return RepoPass(cfg=cfg, repo=repo, head="a" * 40, watermark="a" * 40, self_service=False)

    async def copying(cfg: Any, repo_: Any, budget: Any) -> None:
        during.append(await leases.has_live_holder(refresh_lease_name(org, cfg.namespace)))
        with pytest.raises(ValidationError) as busy:  # pin, set_access and removal take it
            async with grants.refresh_claim(org, cfg.namespace):
                raise AssertionError("the copy holds the index")
        assert busy.value.to_detail()["code"] == "BUSY"
        await fill(cfg, repo_, budget)

    fill = store_fill.fill_when_owed
    monkeypatch.setattr(ingest_pass, "_run_repo", plan)
    monkeypatch.setattr(store_fill, "fill_when_owed", copying)
    monkeypatch.setattr(tier_lags, "publish", _nothing)
    monkeypatch.setattr(history_bound, "publish", _nothing)
    await ingest_pass._run(CodeIngestResult())

    assert during == [True], "the copy runs under the index's refresh lease"
    assert await _store_rows(repo, org, store) == {"alpha": 3072}
    assert not await leases.has_live_holder(refresh_lease_name(org, "own")), "given up after"


async def test_an_index_a_pass_chose_before_the_first_shared_branch_is_copied_only_under_its_lease(
    env: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A ClickHouse worker pass that chose an index before its repository's first shared branch
    was added holds no refresh lease for it: that pass does not copy it, and the next pass,
    which takes the lease first, does."""
    from server.code.app.index import history_bound, ingest_pass, tier_lags
    from server.code.app.index.pass_budget import CodeIngestResult, RepoPass
    from server.code.app.ingest import refresh_lease_name
    from server.core import leases

    repo, org, store, own, entries = env
    shared = entries[1]
    await repo.insert_rows("code_chunks", [_own(org, "a.py", "f", "alpha")])
    registry = [own]  # no shared branch yet
    monkeypatch.setattr(repos, "registry_repos", lambda: registry)
    monkeypatch.setattr(repos, "_content_stores", {})
    ran = _worker_pass(monkeypatch, [own])
    during: list[bool] = []

    async def plan(cfg: Any, *_: Any) -> Any:
        ran.append(cfg.namespace)
        if shared not in registry:  # the first shared branch is added while the pass serves own
            registry.append(shared)
            repos._content_stores[(org, "shared")] = store
        return RepoPass(cfg=cfg, repo=repo, head="a" * 40, watermark="a" * 40, self_service=False)

    async def copying(cfg: Any, repo_: Any, budget: Any) -> None:
        during.append(await leases.has_live_holder(refresh_lease_name(org, cfg.namespace)))
        await fill(cfg, repo_, budget)

    fill = store_fill.fill_when_owed
    monkeypatch.setattr(ingest_pass, "_run_repo", plan)
    monkeypatch.setattr(store_fill, "fill_when_owed", copying)
    monkeypatch.setattr(tier_lags, "publish", _nothing)
    monkeypatch.setattr(history_bound, "publish", _nothing)

    await ingest_pass._run(CodeIngestResult())
    assert during == [], "no copy without the index's refresh lease"
    assert await _store_rows(repo, org, store) == {}

    await ingest_pass._run(CodeIngestResult())
    assert during == [True], "the next pass copies it under the lease"
    assert await _store_rows(repo, org, store) == {"alpha": 3072}
    assert not await leases.has_live_holder(refresh_lease_name(org, "own")), "given up after"


async def test_a_refusal_and_the_status_name_the_holder_of_the_refresh_lease(env: Any) -> None:
    """While the branch's refresh lease is held, a pin is refused `BUSY` naming the holder, and
    the holder is what the branch's status reads (`grants.refresh_holder`); nobody after."""
    from server.code.app.index import store_pin
    from server.code.app.index.grants import refresh_claim
    from server.core.errors import ValidationError

    repo, org, store, _own_cfg, _entries = env
    cfg = repo_config(org=org, namespace="shared", repo=REPO, content_store=store)
    await repo.set_state(org, "shared", "git_head", "a" * 40)
    async with refresh_claim(org, "shared") as held:
        with pytest.raises(ValidationError) as busy:
            await store_pin.pin(cfg)
        detail = busy.value.to_detail()
        assert detail["code"] == "BUSY"
        assert detail.get("holder") == held.lease.holder
        assert held.lease.holder in detail["message"]
        from server.code.app.index.grants import refresh_holder

        found = await refresh_holder(org, "shared")
        assert found is not None and found.holder == held.lease.holder
    assert await refresh_holder(org, "shared") is None


async def test_a_worker_pass_reads_the_registry_under_the_claim_of_a_shared_branch(
    env: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.code.app.index import ingest_pass, repo_registry
    from server.code.app.index.pass_budget import CodeIngestResult
    from server.code.app.ingest import refresh_lease_name
    from server.core import leases

    _repo, org, _store, _own_cfg, entries = env
    ran = _worker_pass(monkeypatch, entries)
    seen: list[tuple[bool, bool]] = []

    async def read(*_: Any, **kw: Any) -> list[Any]:
        seen.append(
            (
                await leases.has_live_holder(refresh_lease_name(org, "shared")),
                kw.get("strict", False),
            )
        )
        return []

    monkeypatch.setattr(repo_registry, "refresh_db_repos", read)
    result = CodeIngestResult()
    await ingest_pass._run(result)
    assert (True, True) in seen, "read strictly, with the lease held"
    assert ran == ["own", "shared"]

    async def unread(*_: Any, **kw: Any) -> list[Any]:
        if kw.get("strict"):
            raise RuntimeError("registry unread")
        return []

    monkeypatch.setattr(repo_registry, "refresh_db_repos", unread)
    await ingest_pass._run(result)
    assert ran == ["own", "shared"], "a registry that cannot be read serves nothing"
    assert any("registry unread" in e for e in result.errors)


async def test_a_worker_pass_stops_an_entry_whose_claim_is_lost(
    env: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The claim a worker pass serves a shared branch under fences the branch's writes: once it
    is lost, a write of the branch fails and the pass goes on with the others."""
    from server.code.app.index import entry_lock, ingest_pass
    from server.code.app.index.entry_lock import EntryLockLost
    from server.code.app.index.pass_budget import CodeIngestResult
    from server.code.app.ingest import refresh_lease_name

    repo, org, store, own, entries = env
    other = repo_config(org=org, namespace="shared2", repo=REPO, content_store=store)
    monkeypatch.setitem(repos._content_stores, (org, "shared2"), store)
    ran = _worker_pass(monkeypatch, [*entries, other])
    stopped: list[str] = []

    async def serving(cfg: Any, *_: Any) -> None:
        if cfg.namespace != "shared":
            ran.append(cfg.namespace)
            return
        lease = entry_lock._current.get()
        assert lease is not None and lease.name == refresh_lease_name(org, "shared"), "fenced by it"
        lease.lost = True
        with pytest.raises(EntryLockLost):  # a write of the branch is refused
            await repo.insert_rows("code_chunks", [_own(org, "a.py", "f", "alpha", ns="shared")])
        stopped.append(cfg.namespace)
        raise EntryLockLost(cfg.namespace)

    monkeypatch.setattr(ingest_pass, "_run_repo", serving)
    result = CodeIngestResult()
    await ingest_pass._run(result)

    assert stopped == ["shared"]
    assert ran == ["own", "shared2"], "the other entries are served"
    assert any(e.startswith(f"{org}/shared") or "EntryLockLost" in e for e in result.errors)


async def test_a_restriction_cleanup_stopped_after_the_store_delete_is_finished_by_the_next(
    env: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The marker is reset before any store row goes: a cleanup stopped between its deletes
    leaves the member rows with a marker that copies the index again once it is widened."""
    repo, org, store, own, _entries = env
    await repo.insert_rows("code_chunks", [_own(org, "a.py", "f", "alpha")])
    await store_fill.fill_when_owed(own, repo, pass_budget())
    assert await repo.get_state(org, "own", store_fill.MARKER_KEY) not in ("", "0")
    _registry_of(monkeypatch, org, {"classification": "restricted"})
    ch = repo._ch
    execute, query_one, query_all = ch.execute, ch.query_one, ch.query_all
    armed: list[bool] = []

    async def deleting(sql: str, *a: Any, **kw: Any) -> Any:
        out = await execute(sql, *a, **kw)
        if sql.startswith("DELETE FROM loom.code_chunks WHERE"):
            armed.append(True)  # the store row is gone: the next statement never runs
        return out

    def stopping(read: Any) -> Any:
        async def run(*a: Any, **kw: Any) -> Any:
            if armed:
                armed.clear()
                raise RuntimeError("stopped")
            return await read(*a, **kw)

        return run

    with monkeypatch.context() as stopped:
        stopped.setattr(ch, "execute", deleting)
        stopped.setattr(ch, "query_one", stopping(query_one))
        stopped.setattr(ch, "query_all", stopping(query_all))
        with pytest.raises(RuntimeError, match="stopped"):
            await store_sweep.free_store(org, store)
    assert await _store_rows(repo, org, store) == {}
    assert await repo.get_state(org, "own", store_fill.MARKER_KEY) == "0"

    _registry_of(monkeypatch, org, {})
    await store_fill.fill_when_owed(own, repo, pass_budget())  # no file was edited

    assert await _store_rows(repo, org, store) == {"alpha": 3072}
    assert await _members(repo, org, "own") == await _own_live(repo, org) != set()


async def test_a_stub_the_store_held_first_has_its_prefix_refreshed_by_the_copy(
    env: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    import json

    from server.core.vectors import code_tables
    from server.settings import settings

    repo, org, store, own, _entries = env
    label = f"prefix:3:{MODEL}"
    with monkeypatch.context() as widths:
        widths.setattr(
            settings,
            "code_vector_tables",
            json.dumps({label: {"table": "loom.code_chunks_prefix", "dim": 3}}),
        )
        code_tables.reset()
        try:
            # another branch wrote the chunk as a stub: its prefix is the placeholder
            await repo.insert_rows(
                "code_chunks", [_own(org, "a.py", "f", "alpha", ns=store, stub=True)]
            )
            await repo.insert_rows("code_chunks", [_own(org, "a.py", "f", "alpha", vec=3.0)])

            await store_fill.fill_when_owed(own, repo, pass_budget())

            rows = await repo._ch.query_all(
                "SELECT embedding, embedding_dim FROM loom.code_chunks_prefix FINAL"
                " WHERE org = {o:String} AND namespace = {s:String} AND tombstoned_at IS NULL"
                " AND embedding_model = {m:String}",
                {"o": org, "s": store, "m": label},
            )
        finally:
            code_tables.reset()

    assert await _store_rows(repo, org, store) == {"alpha": 3072}
    assert [r["embedding_dim"] for r in rows] == [3]
    head = [float(x) for x in rows[0]["embedding"]]
    assert head == pytest.approx([3 / 10**0.5, 0.0, 1 / 10**0.5], abs=0.01), "the winning vector's"


async def test_a_repeated_chunk_with_a_gap_in_its_ordinals_is_copied_with_its_own(env: Any) -> None:
    """The ordinal of a repeat is found from the row's own id, not from the number of rows its
    file has: ordinals 0 and 2 (the one between is gone) are both copied."""
    repo, org, store, own, _entries = env
    await repo.insert_rows(
        "code_chunks",
        [
            _own(org, "a.py", "f", "same", ordinal=0),
            _own(org, "a.py", "f", "same", start=9, ordinal=2),
            _own(org, "a.py", "f", "same", start=20, ordinal=7),
        ],
    )

    await store_fill.fill_when_owed(own, repo, pass_budget())

    digest = hashlib.sha256(b"same").hexdigest()
    rows = await repo._ch.query_all(
        "SELECT chunk_id FROM loom.code_chunks FINAL WHERE org = {o:String} AND namespace = {s:String}",
        {"o": org, "s": store},
    )
    assert {str(r["chunk_id"]) for r in rows} == {
        content_stores.chunk_id_in(store, "a.py", "f", digest, n) for n in (0, 2, 7)
    }
    assert await repo.get_state(org, "own", store_fill.MARKER_KEY) != ""
    assert len(await _members(repo, org, "own")) == 3


async def test_a_chunk_no_ordinal_gives_an_id_for_is_left_out_and_holds_no_marker(
    env: Any, caplog: pytest.LogCaptureFixture
) -> None:
    import uuid

    repo, org, store, own, _entries = env
    odd = {**_own(org, "a.py", "f", "same", ordinal=0), "chunk_id": str(uuid.uuid4())}
    await repo.insert_rows("code_chunks", [odd, _own(org, "b.py", "g", "beta", start=5)])

    await store_fill.fill_when_owed(own, repo, pass_budget())

    assert "chunk(s) have no id in the store" in caplog.text
    assert set(await _store_rows(repo, org, store)) == {"beta"}
    assert await repo.get_state(org, "own", store_fill.MARKER_KEY) != "", "the marker moved on"


async def test_every_stub_a_copy_writes_is_sent_by_a_recovery_that_reads_one_key_a_page(
    env: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the stubs one copy writes into the store share the version the embedding
    recovery pages by: three stubs of the existing index go into the store in one statement,
    the recovery reads one key a page, and every one of them is sent."""
    from server.code.workers import embed_recovery as er
    from server.embedding import embedder as embedders
    from server.settings import settings

    repo, org, store, own, _entries = env
    texts = ["alpha", "beta", "gamma"]
    await repo.insert_rows(
        "code_chunks",
        [_own(org, "a.py", t[0], t, start=1 + 4 * i, stub=True) for i, t in enumerate(texts)],
    )
    await store_fill.fill_when_owed(own, repo, pass_budget())
    assert await _store_rows(repo, org, store) == dict.fromkeys(texts, 0)

    monkeypatch.setattr(settings, "code_embed_recovery_batch", 1)
    inner = embedders._served()
    sent: list[str] = []

    class _Counting:
        model_name = MODEL

        def __getattr__(self, name: str) -> Any:
            return getattr(inner, name)

        async def embed_many(self, batch: list[str]) -> list[list[float]]:
            sent.extend(batch)
            return await inner.embed_many(batch)

    for n in range(len(texts) + 2):
        await er._recover_table(
            "code_chunks",
            [(org, store)],
            repo,
            _Counting(),
            3,
            er.CodeEmbedRecoveryResult(),
            calls=er.OrgCalls(),
            text_of=lambda r: str(r["content"]),
            from_zero=n == 0,
            refused=[],
        )

    assert sorted(sent) == texts

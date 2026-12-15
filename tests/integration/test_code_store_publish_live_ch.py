"""A pinned branch publishes into its repository's store (real ClickHouse, real git).

A pinned member keeps chunk rows of its own, reads them plain and is published into the
store beside the other members: member rows naming its chunks, store rows for the chunks
the store lacks (vectors copied, never embedded again). Four properties:

1. Publish in step: after a commit that adds, changes and deletes a file, the pinned
   branch's member rows equal its own live chunk rows exactly.
2. Conversion: adding a second branch to an indexed plain repository creates the store from
   the source and returns; the source's own pass then publishes it. Its search, grep and
   read answer the same before, during (reads interleaved with the publish) and after, the
   store holds the source's rows, and the new branch embeds only what differs.
3. A branch built from its pinned sibling holds the rows a full build at the same head holds.
4. A pinned branch built from its pinned base is published after its first index.
"""

from __future__ import annotations

import asyncio
import os
import subprocess
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest

from server.code.app.index.store_control import code_store_control
from server.code.app.index.store_control.keeper import lifecycle
from tests.integration._resources import unique_org
from tests.integration._store_registry import registry_rows, seed_registry
from tests.unit.code_fixtures import repo_config

pytestmark = pytest.mark.asyncio

_BASE = {
    "src/lib.py": b"def helper():\n    return 1\n\n\ndef other():\n    return 2\n",
    "src/a.py": b"from lib import helper\n\n\ndef run_a():\n    return helper()\n",
    "src/old.py": b"def retired():\n    return 3\n",
    "src/changed.py": b"def changed():\n    return helper()\n",
    "src/keep.py": b"def keep_me():\n    return 'unchanged'\n",
}
# one file added, one changed, one deleted (src/old.py)
_FEAT = {
    "src/changed.py": b"def changed():\n    return other()\n\n\ndef extra():\n    return helper()\n",
    "src/new.py": b"def fresh():\n    return 4\n",
}


def _git(work: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(work), "-c", "user.name=t", "-c", "user.email=t@example.com", *args],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()


def _commit(work: Path, files: dict[str, bytes], gone: tuple[str, ...] = ()) -> str:
    for path, body in files.items():
        (work / path).parent.mkdir(parents=True, exist_ok=True)
        (work / path).write_bytes(body)
    for path in gone:
        (work / path).unlink()
    _git(work, "add", "-A")
    _git(work, "commit", "-qm", "change")
    return _git(work, "rev-parse", "HEAD")


class _CountingEmbedder:
    """The fake embedder, counting the texts it is asked to embed."""

    def __init__(self, inner: Any) -> None:
        self._inner = inner
        self.model_name = inner.model_name
        self.dim = inner.dim
        self.embedded = 0

    async def embed(self, text: str) -> list[float]:
        self.embedded += 1
        return await self._inner.embed(text)

    async def embed_many(self, texts: list[str]) -> list[list[float]]:
        self.embedded += len(texts)
        return await self._inner.embed_many(texts)


@pytest.fixture
async def env(ch_client: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Any:
    from server.code.app.index import id_seed, repo_registry
    from server.code.domain.index import stores
    from server.code.store.index import CodeRepo, content_store
    from server.core.ch import get_client
    from server.embedding.fake import FakeNGramEmbedder
    from server.settings import settings

    await get_client().connect()
    work = tmp_path / "repo"
    work.mkdir()
    _git(work, "init", "-q", "-b", "main")
    embedder = _CountingEmbedder(FakeNGramEmbedder(dim=settings.embedding_dim))
    monkeypatch.setattr("server.embedding.embedder.get_embedder", lambda: embedder)
    monkeypatch.setattr(settings, "code_ingest_dependents_enabled", True)
    monkeypatch.setattr(settings, "code_closure_repair_enabled", True)
    # These drills build 7 to 20 file repositories from a base: seed whatever the distance.
    monkeypatch.setattr(settings, "code_seed_max_differing_share", 1.0)
    monkeypatch.setattr(settings, "code_scip_lock_dir", str(tmp_path / "locks"))
    org, tag = unique_org("publish"), os.urandom(4).hex()

    def entry(name: str, branch: str) -> Any:
        return repo_config(
            org=org,
            namespace=f"code-{name}-{tag}",
            repo="example/published",
            git_dir=str(work / ".git"),
            git_branch=branch,
            path_prefixes=("src/",),
            source="registry",
        )

    entries = {
        "main": entry("main", "main"),
        "feat": entry("feat", "feat"),
        "feat_pinned": entry("feat-pinned", "feat"),
        "full": entry("feat-full", "feat"),
    }
    monkeypatch.setattr(
        "server.code.domain.index.repos.configured_repos", lambda: list(entries.values())
    )

    async def eligible(_org: str, _ns: str) -> bool:
        return True

    monkeypatch.setattr(content_store, "member_eligible", eligible)
    id_seed.reset()
    stores.reset_for_tests()
    assert await repo_registry.read_stores()
    store = "crs-" + os.urandom(12).hex()
    yield CodeRepo(), entries, work, embedder, org, store
    stores.set_store_rows([])
    id_seed.reset()
    ch = get_client()
    for table in ("loom.code_chunks", "loom.code_chunk_members"):
        for ns in (store, *(c.namespace for c in entries.values())):
            await ch.execute(
                f"ALTER TABLE {table} DELETE WHERE org = {{o:String}} AND namespace = {{n:String}}"
                " SETTINGS mutations_sync = 1",
                {"o": org, "n": ns},
            )


def _registry(org: str, store: str, id_seed: str, members: dict[str, bool]) -> None:
    """The in-process registry: a store and its members (name -> pinned)."""
    from server.code.domain.index import stores

    stores.set_store_rows(
        [
            {
                "org": org,
                "namespace": store,
                "row_kind": "repository",
                "id_seed": id_seed,
                "trunk_namespace": id_seed,
                "active": True,
            }
        ]
        + [
            {
                "org": org,
                "namespace": ns,
                "row_kind": "member",
                "repository": store,
                "store": "" if pinned else store,
                "pinned": int(pinned),
                "active": True,
            }
            for ns, pinned in members.items()
        ]
    )


async def _build_full(repo: Any, cfg: Any, sha: str) -> None:
    from server.code.app.index import gitrepo
    from server.code.app.index.bootstrap import record_backfill_stamps
    from server.code.app.index.ingest import ingest_file
    from server.embedding.embedder import get_embedder

    model = get_embedder().model_name
    paths = sorted(await gitrepo.ls_tree(cfg.git_dir, sha, cfg.path_prefixes))
    for edges_only in (False, True):
        for path in paths:
            await ingest_file(
                repo,
                cfg.org,
                cfg.namespace,
                path=path,
                source=await gitrepo.show_file(cfg.git_dir, sha, path),
                commit_sha=sha,
                embedding_model=model,
                embedder=get_embedder(),
                edges_only=edges_only,
            )
    await repo.set_state(cfg.org, cfg.namespace, "git_head", sha)
    await record_backfill_stamps(repo, cfg.org, cfg.namespace)


async def _ingest_commit(repo: Any, cfg: Any, sha: str, files: dict[str, bytes], gone: Any) -> None:
    from server.code.app.index.ingest import ingest_file, tombstone_file
    from server.embedding.embedder import get_embedder

    model = get_embedder().model_name
    for path, body in files.items():
        await ingest_file(
            repo,
            cfg.org,
            cfg.namespace,
            path=path,
            source=body,
            commit_sha=sha,
            embedding_model=model,
            embedder=get_embedder(),
        )
    for path in gone:
        await tombstone_file(repo, cfg.org, cfg.namespace, path=path, embedding_model=model)
    await repo.set_state(cfg.org, cfg.namespace, "git_head", sha)


async def _build_from_base(repo: Any, cfg: Any, base: Any, head: str) -> None:
    from server.code.app.index import seed
    from server.code.app.index.pass_budget import CodeIngestResult, git_text_source

    await seed.offer(repo, cfg.org, cfg.namespace, [base.namespace])
    for _ in range(10):
        result = CodeIngestResult()
        with git_text_source(cfg.git_dir, head):
            progress = await seed.build_step(cfg, repo, head, result=result)
        assert progress is not None, "the build fell back to a full build"
        assert result.errors == []
        if progress["stage"] != "indexing":
            return
    raise AssertionError("not built in ten calls")


async def _own_rows(ch: Any, cfg: Any) -> set[tuple]:
    """The namespace's own live chunk rows, as a member row would name them."""
    rows = await ch.query_all(
        "SELECT path, chunk_id, start_line, end_line, kind, content_hash"
        " FROM loom.code_chunks FINAL WHERE org = {o:String} AND namespace = {n:String}"
        " AND tombstoned_at IS NULL",
        {"o": cfg.org, "n": cfg.namespace},
    )
    return {_key(r) for r in rows}


async def _member_rows(ch: Any, org: str, ns: str) -> set[tuple]:
    rows = await ch.query_all(
        "SELECT path, chunk_id, start_line, end_line, kind, content_hash"
        " FROM loom.code_chunk_members FINAL WHERE org = {o:String} AND namespace = {n:String}"
        " AND tombstoned_at IS NULL",
        {"o": org, "n": ns},
    )
    return {_key(r) for r in rows}


def _key(r: dict[str, Any]) -> tuple:
    h = r["content_hash"]
    return (
        str(r["path"]),
        str(r["chunk_id"]),
        int(r["start_line"]),
        int(r["end_line"]),
        str(r["kind"]),
        h.decode().rstrip("\x00") if isinstance(h, bytes) else str(h),
    )


async def _store_ids(ch: Any, org: str, store: str) -> dict[str, int]:
    rows = await ch.query_all(
        "SELECT chunk_id, version FROM loom.code_chunks FINAL WHERE org = {o:String}"
        " AND namespace = {s:String} AND tombstoned_at IS NULL",
        {"o": org, "s": store},
    )
    return {str(r["chunk_id"]): int(r["version"]) for r in rows}


async def _answers(cfg: Any) -> dict[str, Any]:
    """What the namespace answers to a search, a grep and a read (volatile fields left out)."""
    from server.code.api.models_grep import CodeGrepInput
    from server.code.api.models_read import CodeReadInput
    from server.code.api.models_search import CodeSearchInput
    from server.code.app.grep import handle_code_grep
    from server.code.app.read import handle_code_read
    from server.code.app.search.handler import handle_code_search
    from server.embedding.embedder import get_embedder

    search = await handle_code_search(
        CodeSearchInput(
            org=cfg.org,
            namespace=cfg.namespace,
            query="return helper other",
            top_k=8,
            legs="lexical",
            fresh=True,
            include_lessons=False,
            deadline_ms=0,
            rerank="none",
            embedding_model=get_embedder().model_name,
        )
    )
    grep = await handle_code_grep(
        CodeGrepInput(org=cfg.org, namespace=cfg.namespace, pattern="return", include_lessons=False)
    )
    read = await handle_code_read(
        CodeReadInput(
            org=cfg.org,
            namespace=cfg.namespace,
            path="src/lib.py",
            start_line=1,
            end_line=6,
            include_lessons=False,
        )
    )
    return {
        "search": sorted((u.unit_id, u.path) for u in search.results),
        "grep": sorted((m["path"], m["line"], m["text"]) for m in grep.matches),
        "read": [
            (r.path, r.start_line, r.end_line, r.status, [w.text for w in r.windows])
            for r in read.results
        ],
    }


async def test_a_pinned_branchs_member_rows_equal_its_live_rows_after_a_commit(env) -> None:
    from server.code.app.index import store_publish
    from server.core.ch import get_client

    repo, entries, work, _embedder, org, store = env
    main = entries["main"]
    main_sha = _commit(work, _BASE)
    await _build_full(repo, main, main_sha)
    _registry(org, store, main.namespace, {main.namespace: True})
    ch = get_client()

    await store_publish.publish(org, main.namespace)

    assert await _member_rows(ch, org, main.namespace) == await _own_rows(ch, main)
    first = await _store_ids(ch, org, store)
    assert set(first) == {k[1] for k in await _own_rows(ch, main)}

    _git(work, "checkout", "-q", "-b", "feat")
    feat_sha = _commit(work, _FEAT, gone=("src/old.py",))
    await _ingest_commit(repo, main, feat_sha, _FEAT, ("src/old.py",))
    # The pass's publish call: the paths its commit touched, found by the rows' versions.
    await store_publish.publish(org, main.namespace)

    own = await _own_rows(ch, main)
    assert await _member_rows(ch, org, main.namespace) == own
    assert not any(k[0] == "src/old.py" for k in own)
    after = await _store_ids(ch, org, store)
    # An unchanged chunk's store row is not rewritten; a new chunk got one; a dropped
    # chunk's store row stays for the sweep (nothing writes a store row away).
    keep = {k[1] for k in own if k[0] == "src/keep.py"}
    assert keep and all(after[c] == first[c] for c in keep)
    assert {k[1] for k in own} <= set(after)
    assert set(first) <= set(after)


async def test_the_publish_of_a_pass_runs_for_a_pinned_member_only(env, monkeypatch) -> None:
    from server.code.app.index import ingest_pass, store_publish
    from server.code.app.index.pass_budget import CodeIngestResult

    repo, entries, _work, _embedder, org, store = env
    main, feat = entries["main"], entries["feat"]
    _registry(org, store, main.namespace, {main.namespace: True, feat.namespace: False})
    calls: list[str] = []

    async def fake_publish(o: str, ns: str, **_: Any) -> Any:
        calls.append(ns)

    monkeypatch.setattr(store_publish, "publish", fake_publish)
    result = CodeIngestResult()
    for cfg in (main, feat):
        await ingest_pass.publish_pinned(cfg, result)

    assert calls == [main.namespace]
    assert result.errors == []


async def _drop_store_rows(ch: Any, org: str, store: str) -> None:
    for table in ("loom.code_chunks", "loom.code_chunk_members"):
        await ch.execute(
            f"ALTER TABLE {table} DELETE WHERE org = {{o:String}} AND namespace = {{n:String}}"
            " SETTINGS mutations_sync = 1",
            {"o": org, "n": store},
        )


async def test_a_branch_built_from_its_pinned_sibling_holds_a_full_builds_rows(env) -> None:
    from server.code.store.index import content_store
    from server.core.ch import get_client

    repo, entries, work, _embedder, org, store = env
    main, feat, full = entries["main"], entries["feat"], entries["full"]
    main_sha = _commit(work, _BASE)
    _git(work, "checkout", "-q", "-b", "feat")
    feat_sha = _commit(work, _FEAT, gone=("src/old.py",))
    await _build_full(repo, main, main_sha)
    await _build_full(repo, full, feat_sha)
    _registry(org, store, main.namespace, {main.namespace: True, feat.namespace: False})
    from server.code.app.index import store_publish

    await store_publish.publish(org, main.namespace)
    ch = get_client()

    await _build_from_base(repo, feat, main, feat_sha)

    cols = "path, scope, content_hash, start_line, end_line, kind, content"

    async def chunks(cfg: Any) -> list[tuple]:
        src = await content_store.chunk_source(cfg.org, cfg.namespace)
        rows = await ch.query_all(
            *src.bind(
                f"SELECT {cols} FROM loom.code_chunks FINAL WHERE org = {{org:String}}"
                f" AND namespace = {{ns:String}} AND tombstoned_at IS NULL ORDER BY {cols}",
                {"org": cfg.org, "ns": cfg.namespace},
            )
        )
        return sorted(
            tuple(v.decode().rstrip("\x00") if isinstance(v, bytes) else v for v in r.values())
            for r in rows
        )

    assert await chunks(feat) == await chunks(full)
    assert await chunks(feat)
    # nothing is written under the member's own name
    n = await ch.query_one(
        "SELECT count() AS n FROM loom.code_chunks WHERE org = {o:String} AND namespace = {n:String}",
        {"o": org, "n": feat.namespace},
    )
    assert int(n["n"]) == 0


async def test_a_pinned_branch_built_from_its_pinned_base_is_published_after_its_first_index(
    env,
) -> None:
    from server.code.app.index import store_publish
    from server.core.ch import get_client

    repo, entries, work, embedder, org, store = env
    main, pinned = entries["main"], entries["feat_pinned"]
    main_sha = _commit(work, _BASE)
    _git(work, "checkout", "-q", "-b", "feat")
    feat_sha = _commit(work, _FEAT, gone=("src/old.py",))
    await _build_full(repo, main, main_sha)
    _registry(org, store, main.namespace, {main.namespace: True, pinned.namespace: True})
    ch = get_client()
    await store_publish.publish(org, main.namespace)
    before = await _store_ids(ch, org, store)
    embedder.embedded = 0

    await _build_from_base(repo, pinned, main, feat_sha)
    await store_publish.publish(org, pinned.namespace)

    own = await _own_rows(ch, pinned)
    assert own and await _member_rows(ch, org, pinned.namespace) == own
    after = await _store_ids(ch, org, store)
    assert {k[1] for k in own} <= set(after)
    new_rows = set(after) - set(before)
    assert 0 < embedder.embedded <= len(new_rows)
    # the shared chunks' store rows are the base's, not rewritten
    shared = {k[1] for k in own} & set(before)
    assert shared and all(after[c] == before[c] for c in shared)


async def test_a_second_branch_converts_a_plain_repository_without_moving_its_reads(
    env, monkeypatch
) -> None:
    from server.code.app.index import store_publish
    from server.code.domain.index import stores
    from server.core.ch import get_client

    repo, entries, work, embedder, org, _store = env
    main = entries["main"]
    main_sha = _commit(work, _BASE)
    await _build_full(repo, main, main_sha)
    ch = get_client()
    own_before = await _own_rows(ch, main)
    before = await _answers(main)
    assert before["search"] and before["grep"] and before["read"][0][3] == "complete"
    monkeypatch.setattr(lifecycle, "fleet", SimpleNamespace(require_fleet_reads_stores=AsyncMock()))

    during: list[dict[str, Any]] = []
    real_publish = store_publish.publish
    started, finished = asyncio.Event(), asyncio.Event()

    async def slow_publish(*a: Any, **kw: Any) -> Any:
        started.set()
        try:
            return await real_publish(*a, **kw)
        finally:
            finished.set()

    monkeypatch.setattr(store_publish, "publish", slow_publish)

    async def reader() -> None:
        await started.wait()
        while not finished.is_set():
            during.append(await _answers(main))

    reading = asyncio.create_task(reader())
    embedder.embedded = 0
    # The add registers the store and returns; the source's ingest pass publishes it.
    name = await code_store_control().convert_to_store(org, main)
    assert not started.is_set(), "the add published"
    await slow_publish(org, main.namespace)
    await asyncio.wait_for(reading, 60)

    assert stores.membership(org, main.namespace) == name
    assert stores.is_pinned(org, main.namespace)
    assert stores.store_of(org, main.namespace) == ""  # the source serves plain
    assert stores.store(org, name).id_seed == main.namespace
    assert during, "no read ran while the publish did"
    assert all(a == before for a in during)
    assert await _answers(main) == before
    # The store holds the source's rows, the source's own rows are untouched.
    assert set(await _store_ids(ch, org, name)) == {k[1] for k in own_before}
    assert await _own_rows(ch, main) == own_before
    assert await _member_rows(ch, org, main.namespace) == own_before
    # The vectors were copied, not embedded again.
    n = await ch.query_one(
        "SELECT countIf(length(embedding) > 0 AND embedding_dim > 0) AS v, count() AS n"
        " FROM loom.code_chunks FINAL WHERE org = {o:String} AND namespace = {s:String}",
        {"o": org, "s": name},
    )
    assert int(n["v"]) == int(n["n"]) > 0
    assert embedder.embedded == 0
    await _drop_store_rows(ch, org, name)


async def test_the_new_branch_of_a_converted_repository_embeds_only_its_diff(
    env, monkeypatch
) -> None:
    from server.core.ch import get_client

    repo, entries, work, embedder, org, _store = env
    main, feat = entries["main"], entries["feat"]
    main_sha = _commit(work, _BASE)
    _git(work, "checkout", "-q", "-b", "feat")
    feat_sha = _commit(work, _FEAT, gone=("src/old.py",))
    _git(work, "checkout", "-q", "main")
    await _build_full(repo, main, main_sha)
    monkeypatch.setattr(lifecycle, "fleet", SimpleNamespace(require_fleet_reads_stores=AsyncMock()))
    ch = get_client()
    name = await code_store_control().convert_to_store(org, main)
    from server.code.app.index import store_publish

    await store_publish.publish(org, main.namespace)  # the source's own pass
    store_before = await _store_ids(ch, org, name)
    # The branch is registered as an unpinned member before it indexes.
    from server.code.store.index import CodeRepo

    await seed_registry(
        CodeRepo(),
        [
            {
                "org": org,
                "namespace": feat.namespace,
                "row_kind": "member",
                "repository": name,
                "store": name,
                "pinned": 0,
                "active": True,
            }
        ],
    )
    from server.code.app.index import repo_registry

    assert await repo_registry.read_stores()
    embedder.embedded = 0

    await _build_from_base(repo, feat, main, feat_sha)

    store_after = await _store_ids(ch, org, name)
    new_rows = set(store_after) - set(store_before)
    assert new_rows, "the branch's diff has chunks the store lacked"
    assert 0 < embedder.embedded <= len(new_rows)
    assert embedder.embedded < len(store_before)  # not a full build
    await _drop_store_rows(ch, org, name)


async def test_two_branches_added_at_once_to_a_plain_repository_create_one_store(
    env, monkeypatch
) -> None:
    """Both adds find no store, and both would create one: the first is held at the write of
    its store rows while the second arrives. The repository ends with one store, and the
    second add joins it instead of leaving a repository row no member names."""
    from server.code.domain.index import stores
    from server.code.store.index import CodeRepo
    from server.core.ch import get_client

    repo, entries, work, _embedder, org, _store = env
    main = entries["main"]
    await _build_full(repo, main, _commit(work, _BASE))
    monkeypatch.setattr(lifecycle, "fleet", SimpleNamespace(require_fleet_reads_stores=AsyncMock()))
    held, gate = asyncio.Event(), asyncio.Event()
    real_insert = CodeRepo.create_store_key
    first = True

    async def slow_first_insert(self: Any, key: str, body: dict[str, Any]) -> Any:
        nonlocal first
        if first:
            first = False
            held.set()
            await gate.wait()
        return await real_insert(self, key, body)

    monkeypatch.setattr(CodeRepo, "create_store_key", slow_first_insert)
    a = asyncio.create_task(code_store_control().convert_to_store(org, main))
    await asyncio.wait_for(held.wait(), 30)
    b = asyncio.create_task(code_store_control().convert_to_store(org, main))
    await asyncio.sleep(1.0)  # the second add reaches the creation while the first is held
    gate.set()
    names = await asyncio.wait_for(asyncio.gather(a, b), 120)

    ch = get_client()
    rows = [
        r
        for r in await registry_rows()
        if r["org"] == org and r["row_kind"] == "repository" and r["active"]
    ]
    assert len({r["namespace"] for r in rows}) == 1, "one repository, one store"
    assert names[0] == names[1] == rows[0]["namespace"]
    assert stores.membership(org, main.namespace) == names[0]
    await _drop_store_rows(ch, org, names[0])

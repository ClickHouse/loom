"""The store is seeded in the background, from indexes at a known commit (real ClickHouse, real git).

Three properties of a repository that gains a second branch:

1. A base that advances while a branch is seeded from it, or whose publication is
   interrupted, never exposes rows of two commits: the branch's reads answer INDEXING until
   its first index is complete at its head, and the rows it ends with are a full build's.
2. `code.repo.add_branch` on an index with no store returns at once; a worker pass
   publishes the source in batches, and the new branch's first index waits for it.
3. Two indexes of one repository built separately (their chunk ids numbered by different
   seeds) join the store when a third branch creates it, each published as a pinned member
   under the store's ids, while both keep serving; no vector is embedded again.
"""

from __future__ import annotations

from typing import Any

import pytest

from server.code.app.index.store_control import code_store_control
from server.code.app.index.store_control.keeper import fleet as store_fleet
from tests.integration import _store_fleet_fakes as fleet_fakes
from tests.integration._store_registry import seed_registry
from tests.integration.test_code_store_publish_live_ch import (
    _BASE,
    _FEAT,
    _answers,
    _build_from_base,
    _build_full,
    _commit,
    _git,
    _ingest_commit,
    _member_rows,
    _own_rows,
    _store_ids,
)
from tests.integration.test_code_store_publish_live_ch import env as _publish_env

pytestmark = pytest.mark.asyncio

# The publish drills' environment: a private repository, its entries and the counting embedder.
env = _publish_env

IN_PASS: list[int] = []  # non-empty while the source's own ingest pass publishes
# The base's next commit: two files change, so a branch holding one and not the other is
# plainly two commits.
_NEXT = {
    "src/lib.py": b"def helper():\n    return 11\n\n\ndef other():\n    return 2\n",
    "src/keep.py": b"def keep_me():\n    return 'changed by the next commit'\n",
}


async def _contents(cfg: Any) -> dict[str, tuple[str, ...]]:
    """The chunk text the namespace reads, per path, the way every read statement does."""
    from server.code.store.index import content_store
    from server.core.ch import get_client

    src = await content_store.chunk_source(cfg.org, cfg.namespace)
    rows = await get_client().query_all(
        *src.bind(
            "SELECT path, content FROM loom.code_chunks FINAL WHERE org = {org:String}"
            " AND namespace = {ns:String} AND tombstoned_at IS NULL ORDER BY path, content",
            {"org": cfg.org, "ns": cfg.namespace},
        )
    )
    out: dict[str, list[str]] = {}
    for r in rows:
        out.setdefault(str(r["path"]), []).append(str(r["content"]))
    return {p: tuple(v) for p, v in out.items()}


async def _readable(cfg: Any) -> bool:
    """Whether a code read of the branch is admitted now: the namespace is not being seeded
    (`common.seeding`, the test of the one gate every code.* read passes,
    `transport.gates.refuse_unpublished`)."""
    from server.code.app.common import seeding

    return not await seeding(cfg.org, cfg.namespace)


async def _converted(env: Any, monkeypatch: pytest.MonkeyPatch) -> tuple[Any, ...]:
    """main indexed at its first commit and converted to a store; the new branch (feat, at
    a head holding the next commit and the feature's) registered as an unpinned member."""
    from server.code.app.index import repo_registry
    from server.code.store.index import CodeRepo

    repo, entries, work, embedder, org, _store = env
    main, feat, full = entries["main"], entries["feat"], entries["full"]
    first = _commit(work, _BASE)
    nxt = _commit(work, _NEXT)
    _git(work, "checkout", "-q", "-b", "feat")
    head = _commit(work, _FEAT, gone=("src/old.py",))
    _git(work, "checkout", "-q", "main")
    await _build_full(repo, full, head)
    await _build_full(repo, main, first)
    monkeypatch.setattr(store_fleet, "fleet_reads_stores", fleet_fakes.reads(True))
    name = await code_store_control().convert_to_store(org, main)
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
    assert await repo_registry.read_stores()
    return repo, main, feat, full, org, name, nxt, head, embedder


async def _seed(
    repo: Any, feat: Any, main: Any, head: str, probe: Any, monkeypatch: Any, *, tries: int = 12
) -> None:
    """Drive the build from the base one step at a time, probing the branch's reads between
    steps; a step that raises (an interrupted publication) is repeated, as the next pass does."""
    from server.code.app.index import ingest_pass, seed
    from server.code.app.index.pass_budget import CodeIngestResult, git_text_source

    real_heal = seed._heal_phase
    cut: list[int] = []

    async def heal_cut_once(*a: Any, **kw: Any) -> int:
        # The pass budget ends right after the copy: the rows are the base's, the branch
        # is not healed to its head yet, and the next pass finishes it.
        if not cut:
            cut.append(1)
            return 1
        return await real_heal(*a, **kw)

    monkeypatch.setattr(seed, "_heal_phase", heal_cut_once)
    await seed.offer(repo, feat.org, feat.namespace, [main.namespace])
    for _ in range(tries):
        # The source's own ingest pass, which publishes it; the branch's pass follows.
        passed = CodeIngestResult()
        IN_PASS.append(1)
        try:
            await ingest_pass.publish_pinned(main, passed)
        finally:
            IN_PASS.pop()
        assert all(": publish:" in e for e in passed.errors)  # an interrupted one is repeated
        result = CodeIngestResult()
        try:
            with git_text_source(feat.git_dir, head):
                progress = await seed.build_step(feat, repo, head, result=result)
        except RuntimeError:
            progress = {"stage": "indexing"}
        await probe()
        assert progress is not None, "the build fell back to a full build"
        if progress["stage"] != "indexing":
            return
    raise AssertionError("not built in the steps allowed")


def _probe_of(feat: Any, full_rows: dict[str, tuple[str, ...]], seen: list[str]) -> Any:
    async def probe() -> None:
        if not await _readable(feat):
            seen.append("gated")
            return
        rows = await _contents(feat)
        seen.append("whole" if rows == full_rows else "mixed")

    return probe


async def test_a_base_that_advances_while_the_branch_is_seeded_never_serves_two_commits(
    env, monkeypatch
) -> None:
    from server.code.app.index import store_publish

    repo, main, feat, full, org, name, nxt, head, _embedder = await _converted(env, monkeypatch)
    full_rows = await _contents(full)
    real = store_publish.publish
    advanced: list[int] = []

    async def advance_after_publish(*a: Any, **kw: Any) -> Any:
        out = await real(*a, **kw)
        # the publish the branch's copy makes, not the source's own pass's
        if not advanced and not IN_PASS:
            advanced.append(1)
            await _ingest_commit(repo, main, nxt, _NEXT, ())
        return out

    monkeypatch.setattr(store_publish, "publish", advance_after_publish)
    seen: list[str] = []
    await _seed(repo, feat, main, head, _probe_of(feat, full_rows, seen), monkeypatch)

    assert advanced, "the base never advanced during the seed"
    assert "mixed" not in seen, seen
    assert await _contents(feat) == full_rows
    assert await _readable(feat)


async def test_an_interrupted_publication_is_caught_up_by_the_retry(env, monkeypatch) -> None:
    from server.code.store.index import CodeRepo

    repo, main, feat, full, org, name, nxt, head, _embedder = await _converted(env, monkeypatch)
    full_rows = await _contents(full)
    await _ingest_commit(repo, main, nxt, _NEXT, ())
    real = CodeRepo.publish_member_rows
    calls: list[int] = []

    async def dies_once(self: Any, *a: Any, **kw: Any) -> Any:
        calls.append(1)
        if len(calls) == 1:
            raise RuntimeError("the publication was interrupted")
        return await real(self, *a, **kw)

    monkeypatch.setattr(CodeRepo, "publish_member_rows", dies_once)
    seen: list[str] = []
    await _seed(repo, feat, main, head, _probe_of(feat, full_rows, seen), monkeypatch)

    assert len(calls) > 1, "the publication was never interrupted"
    assert "mixed" not in seen, seen
    assert await _contents(feat) == full_rows


async def test_a_second_branch_returns_at_once_and_the_source_is_published_in_the_background(
    env, monkeypatch
) -> None:
    from server.code.app.index import ingest_pass, seed, store_publish
    from server.code.app.index import repo_registry as reg
    from server.code.app.index.pass_budget import CodeIngestResult, git_text_source
    from server.code.domain.index import stores
    from server.code.store.index import CodeRepo
    from server.core.ch import get_client
    from server.settings import settings

    repo, entries, work, _embedder, org, _store = env
    main, feat, full = entries["main"], entries["feat"], entries["full"]
    first = _commit(work, _BASE)
    _git(work, "checkout", "-q", "-b", "feat")
    head = _commit(work, _FEAT, gone=("src/old.py",))
    _git(work, "checkout", "-q", "main")
    await _build_full(repo, full, head)
    await _build_full(repo, main, first)
    ch = get_client()
    monkeypatch.setattr(store_fleet, "fleet_reads_stores", fleet_fakes.reads(True))
    monkeypatch.setattr(store_publish, "_BATCH_PATHS", 2)
    monkeypatch.setattr(settings, "code_store_publish_batches_per_pass", 1)
    real = store_publish.publish

    async def refused(*a: Any, **kw: Any) -> Any:
        raise AssertionError("the add publishes nothing: its source's ingest pass does")

    monkeypatch.setattr(store_publish, "publish", refused)
    name = await code_store_control().convert_to_store(org, main)
    monkeypatch.setattr(store_publish, "publish", real)

    # Registered and returned: the store holds nothing, the source serves plain.
    assert stores.is_pinned(org, main.namespace) and stores.store_of(org, main.namespace) == ""
    assert await _store_ids(ch, org, name) == {}
    assert not await store_publish.published_at_head(org, main.namespace)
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
    assert await reg.read_stores()
    await seed.offer(repo, org, feat.namespace, [main.namespace])

    async def branch_pass() -> dict[str, Any] | None:
        with git_text_source(feat.git_dir, head):
            return await seed.build_step(feat, repo, head, result=CodeIngestResult())

    waiting = await branch_pass()
    assert waiting is not None and waiting["stage"] == "indexing"  # it waits, not a full build
    assert await _contents(feat) == {}
    assert not await _readable(feat)

    # The worker passes of the source: one batch each, one of them interrupted.
    owed = len(await _own_rows(ch, main))
    first_call = await real(org, main.namespace, max_batches=1)
    assert not first_call.done and first_call.paths == 5
    state = await repo.get_state(org, main.namespace, store_publish.CURSOR_KEY)
    assert state, "an interrupted publication leaves its cursor"
    seen_batches = await _store_ids(ch, org, name)
    assert 0 < len(seen_batches) < owed

    real_rows = CodeRepo.publish_member_rows
    died: list[int] = []

    async def dies_once(self: Any, *a: Any, **kw: Any) -> Any:
        if not died:
            died.append(1)
            raise RuntimeError("the worker died")
        return await real_rows(self, *a, **kw)

    monkeypatch.setattr(CodeRepo, "publish_member_rows", dies_once)
    passed = CodeIngestResult()
    await ingest_pass.publish_pinned(main, passed)
    assert died and passed.errors  # the pass failed, its cursor stays
    assert (await branch_pass())["stage"] == "indexing"  # still waiting
    resumed = await real(org, main.namespace, max_batches=1)
    assert resumed.paths == 3  # from the cursor: the 2 paths done are not listed again
    last = await real(org, main.namespace, max_batches=1)
    assert last.done and last.paths == 1
    assert await store_publish.published_at_head(org, main.namespace)
    assert await repo.get_state(org, main.namespace, store_publish.CURSOR_KEY) == ""

    # Now the branch's first index starts, from the published source.
    for _ in range(10):
        progress = await branch_pass()
        assert progress is not None
        if progress["stage"] != "indexing":
            break
    else:
        raise AssertionError("not built in ten calls")
    assert await _readable(feat)
    assert await _contents(feat) == await _contents(full)


async def test_two_branches_indexed_separately_join_the_store_a_third_creates(
    env, monkeypatch
) -> None:
    from server.code.app.index import ingest_pass, store_publish
    from server.code.app.index.pass_budget import CodeIngestResult
    from server.code.domain.index import stores
    from server.code.domain.index.chunk_id import chunk_id_for
    from server.core.ch import get_client

    repo, entries, work, embedder, org, _store = env
    main, old, third = entries["main"], entries["full"], entries["feat"]
    first = _commit(work, _BASE)
    _git(work, "checkout", "-q", "-b", "feat")
    head = _commit(work, _FEAT, gone=("src/old.py",))
    _git(work, "checkout", "-q", "main")
    await _build_full(repo, old, head)
    await _build_full(repo, main, first)
    # The third branch is not indexed yet: only two indexes exist when the store is created.
    monkeypatch.setattr("server.code.domain.index.repos.configured_repos", lambda: [main, old])
    ch = get_client()
    monkeypatch.setattr(store_fleet, "fleet_reads_stores", fleet_fakes.reads(True))
    main_own, old_own = await _own_rows(ch, main), await _own_rows(ch, old)
    served_before, old_before = await _answers(main), await _answers(old)
    assert {k[1] for k in main_own} & {k[1] for k in old_own} == set()  # numbered apart
    embedder.embedded = 0

    name = await code_store_control().convert_to_store(org, main)
    # Both serve plain from the moment the store exists, and keep doing so.
    assert stores.membership(org, old.namespace) == name and stores.is_pinned(org, old.namespace)
    assert stores.store_of(org, old.namespace) == "" and stores.store_of(org, main.namespace) == ""
    assert stores.membership(org, third.namespace) == ""
    assert await _answers(old) == old_before and await _answers(main) == served_before

    during: list[Any] = []
    for cfg in (main, old):
        result = CodeIngestResult()
        await ingest_pass.publish_pinned(cfg, result)
        assert result.errors == []
        during.append(await _answers(old))
    assert all(a == old_before for a in during)

    # The store holds the union of the two indexes' content, each id the store's own.
    rows = await ch.query_all(
        "SELECT path, scope, toString(content_hash) AS h FROM loom.code_chunks FINAL"
        " WHERE org = {o:String} AND namespace IN {n:Array(String)} AND tombstoned_at IS NULL",
        {"o": org, "n": [main.namespace, old.namespace]},
    )
    seed = stores.store(org, name).id_seed
    assert seed == main.namespace
    want = {chunk_id_for(seed, r["path"], r["scope"], r["h"]) for r in rows}
    assert set(await _store_ids(ch, org, name)) == want
    assert len(want) < len(main_own) + len(old_own)  # the same content is held once
    named = {k[1] for k in await _member_rows(ch, org, old.namespace)}
    assert named <= want and len(named) == len(old_own)
    assert {k[1] for k in await _member_rows(ch, org, main.namespace)} == {k[1] for k in main_own}
    # Their own rows are untouched, and nothing was embedded for the backfill.
    assert await _own_rows(ch, main) == main_own and await _own_rows(ch, old) == old_own
    assert embedder.embedded == 0
    n = await ch.query_one(
        "SELECT countIf(length(embedding) > 0 AND embedding_dim > 0) AS v, count() AS n"
        " FROM loom.code_chunks FINAL WHERE org = {o:String} AND namespace = {s:String}",
        {"o": org, "s": name},
    )
    assert int(n["v"]) == int(n["n"]) == len(want)
    assert await _answers(old) == old_before and await _answers(main) == served_before
    # A publication run again names the same rows (an id mapped once is mapped the same).
    again = await store_publish.publish(org, old.namespace, full=True)
    assert again.store_rows == 0
    assert {k[1] for k in await _member_rows(ch, org, old.namespace)} == named

    # The third branch joins the store and is built from the published source.
    from server.code.app.index import repo_registry
    from server.code.store.index import CodeRepo

    monkeypatch.setattr(
        "server.code.domain.index.repos.configured_repos", lambda: [main, old, third]
    )
    await seed_registry(
        CodeRepo(),
        [
            {
                "org": org,
                "namespace": third.namespace,
                "row_kind": "member",
                "repository": name,
                "store": name,
                "pinned": 0,
                "active": True,
            }
        ],
    )
    assert await repo_registry.read_stores()
    await _build_from_base(repo, third, main, head)
    assert {stores.membership(org, c.namespace) for c in (main, old, third)} == {name}
    assert await _contents(third) == await _contents(old)
    assert want <= set(await _store_ids(ch, org, name))


async def test_the_sweep_forms_the_store_of_a_repository_that_already_holds_two_indexes(
    env, monkeypatch
) -> None:
    """The upgrade backfill (a repository with several indexed branches gets its
    membership from those indexes while they serve): two indexes of one repository
    exist before any `add_branch` runs on this build, nothing holds a store, and the store
    sweep alone forms the store with both as pinned members; every read answers as before."""
    from server.code.app.index import repo_registry, store_sweep
    from server.code.domain.index import stores
    from server.core.ch import get_client

    repo, entries, work, embedder, org, _store = env
    main, old = entries["main"], entries["full"]
    first = _commit(work, _BASE)
    _git(work, "checkout", "-q", "-b", "feat")
    head = _commit(work, _FEAT, gone=("src/old.py",))
    _git(work, "checkout", "-q", "main")
    await _build_full(repo, old, head)
    await _build_full(repo, main, first)
    monkeypatch.setattr("server.code.domain.index.repos.configured_repos", lambda: [main, old])
    monkeypatch.setattr(store_fleet, "fleet_reads_stores", fleet_fakes.reads(True))
    ch = get_client()
    assert await repo_registry.read_stores() is True
    assert stores.membership(org, main.namespace) == stores.membership(org, old.namespace) == ""
    served_before, old_before = await _answers(main), await _answers(old)
    own_before = (await _own_rows(ch, main), await _own_rows(ch, old))
    embedder.embedded = 0

    await store_sweep.sweep_all()

    name = stores.membership(org, main.namespace)
    assert name and stores.membership(org, old.namespace) == name
    assert stores.is_pinned(org, main.namespace) and stores.is_pinned(org, old.namespace)
    assert stores.store_of(org, main.namespace) == stores.store_of(org, old.namespace) == ""
    assert await _answers(main) == served_before and await _answers(old) == old_before
    assert (await _own_rows(ch, main), await _own_rows(ch, old)) == own_before
    assert embedder.embedded == 0
    # A second pass finds nothing left to bring in and forms no second store.
    assert await store_sweep.backfill_repositories() == []
    assert stores.membership(org, main.namespace) == name


async def test_a_branch_is_not_seeded_from_a_sibling_that_keeps_its_own_rows(
    env, monkeypatch
) -> None:
    """An index the sweep moved out of the store keeps its own chunk rows and has no member
    rows. A branch that reads through the store offered it as its base is not built from it
    (the copy would take its manifest and none of its chunks, and every later pass would skip
    the unchanged files): it takes the full build, and holds as many chunks as the sibling."""
    from server.code.app.index import repo_registry, seed
    from server.code.app.index.pass_budget import CodeIngestResult, git_text_source
    from server.code.store.index import CodeRepo

    repo, main, feat, sibling, org, name, nxt, head, _embedder = await _converted(env, monkeypatch)
    await seed_registry(
        CodeRepo(),
        [
            {
                "org": org,
                "namespace": sibling.namespace,
                "row_kind": "member",
                "repository": name,
                "store": "",
                "pinned": 0,
                "active": True,
            }
        ],
    )
    assert await repo_registry.read_stores() is True
    want = await _contents(sibling)
    assert sum(map(len, want.values())) > 0, "the sibling holds chunks of its own"

    await seed.offer(repo, org, feat.namespace, [sibling.namespace])
    progress: dict[str, Any] | None = {"stage": "indexing"}
    for _ in range(10):
        with git_text_source(feat.git_dir, head):
            progress = await seed.build_step(feat, repo, head, result=CodeIngestResult())
        if progress is None or progress["stage"] != "indexing":
            break
    else:
        raise AssertionError("not built in ten steps")
    if progress is None:
        await _build_full(repo, feat, head)  # what the pass does with a branch that is not seeded

    got = await _contents(feat)
    assert sum(map(len, got.values())) == sum(map(len, want.values()))
    assert got == want

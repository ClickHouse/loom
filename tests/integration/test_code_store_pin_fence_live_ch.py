"""A pin or an unpin never loses a write an ingest pass makes beside it (real ClickHouse, real git).

An ingest pass writes by the mapping it reads (a pinned member: rows of its own, then a
publish into the store; an unpinned one: member rows). A toggle that copies or drops rows
while such a pass is running under the old mapping loses the pass's write: a pin that
copied before the pass wrote leaves the file in the member rows only, and an unpin that
drops the own rows before the pass publishes leaves it in no row at all. The toggle holds
the member's entry lease from before its copy until the fleet has read the switch (and
the own rows are dropped); a pass takes the lease of every store member it serves for its
whole run and skips the member while it is held.

Three cases, each ending with no write lost, the member's own rows equal to its member
rows (pinned), and its reads finding the write:

A. a pin held between its copy and its switch, a commit arriving meanwhile;
B. an unpin switched but not settled, a pass starting meanwhile in a process that has not
   read the switch;
C. an unpin arriving while a pass that began under the pinned mapping is still to publish.
"""

from __future__ import annotations

import asyncio
import os
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest

from server.code.app.index.store_control.keeper import fleet as store_fleet
from server.code.app.index.store_control.keeper import membership
from tests.integration import _store_fleet_fakes as fleet_fakes
from tests.integration._resources import unique_org
from tests.integration._store_registry import seed_registry
from tests.unit.code_fixtures import repo_config

pytestmark = pytest.mark.asyncio

_BASE = {
    "src/lib.py": b"def helper():\n    return 1\n\n\ndef other():\n    return 2\n",
    "src/a.py": b"from lib import helper\n\n\ndef run_a():\n    return helper()\n",
    "src/keep.py": b"def keep_me():\n    return 'unchanged'\n",
}
_FEAT = {"src/changed.py": b"def changed():\n    return other()\n"}


def _git(work: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(work), "-c", "user.name=t", "-c", "user.email=t@example.com", *args],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()


def _commit(work: Path, files: dict[str, bytes]) -> str:
    for path, body in files.items():
        (work / path).parent.mkdir(parents=True, exist_ok=True)
        (work / path).write_bytes(body)
    _git(work, "add", "-A")
    _git(work, "commit", "-qm", "change")
    return _git(work, "rev-parse", "HEAD")


def _fresh_file(tag: str) -> dict[str, bytes]:
    return {
        f"src/fresh_{tag}.py": (f"def fresh_{tag}():\n    return 'fencenugget{tag}'\n".encode())
    }


@dataclass
class Fence:
    repo: Any
    org: str
    store: str
    work: Path
    src: Any
    moves: Any
    ch: Any


@pytest.fixture
async def fence(ch_client: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Any:
    from server.code.app.index import id_seed, repo_registry, store_publish
    from server.code.domain.index import stores
    from server.code.store.index import CodeRepo, content_store
    from server.core.ch import get_client
    from server.embedding.embedder import get_embedder  # noqa: F401
    from server.embedding.fake import FakeNGramEmbedder
    from server.settings import settings

    await get_client().connect()
    work = tmp_path / "repo"
    work.mkdir()
    _git(work, "init", "-q", "-b", "main")
    embedder = FakeNGramEmbedder(dim=settings.embedding_dim)
    monkeypatch.setattr("server.embedding.embedder.get_embedder", lambda: embedder)
    monkeypatch.setattr(settings, "code_scip_lock_dir", str(tmp_path / "locks"))
    monkeypatch.setattr(settings, "code_intel_enabled", True)
    monkeypatch.setattr(settings, "code_store_intent_grace_seconds", 0)
    monkeypatch.setattr(settings, "code_store_lease_wait_seconds", 60.0)
    org, tag = unique_org("fence"), os.urandom(4).hex()

    def entry(name: str, branch: str) -> Any:
        return repo_config(
            org=org,
            namespace=f"code-{name}-{tag}",
            repo="example/fenced",
            git_dir=str(work / ".git"),
            git_branch=branch,
            path_prefixes=("src/",),
            source="registry",
        )

    src, moves = entry("src", "main"), entry("moves", "moves")
    monkeypatch.setattr("server.code.domain.index.repos.configured_repos", lambda: [src, moves])

    async def eligible(_org: str, _ns: str) -> bool:
        return True

    monkeypatch.setattr(content_store, "member_eligible", eligible)
    # Every live process reads the registry as the last write left it, unless a case says not.
    monkeypatch.setattr(store_fleet, "reached", fleet_fakes.reached(True))
    monkeypatch.setattr(store_fleet, "fleet_reads_stores", fleet_fakes.reads(True))
    id_seed.reset()
    stores.reset_for_tests()
    repo = CodeRepo()
    main_sha = _commit(work, _BASE)
    _git(work, "checkout", "-q", "-b", "moves")
    feat_sha = _commit(work, _FEAT)
    _git(work, "checkout", "-q", "main")
    store = "crs-" + os.urandom(12).hex()
    row = {"org": org, "id_seed": "", "trunk_namespace": "", "pinned": 0, "active": True}
    await seed_registry(
        repo,
        [
            {
                **row,
                "namespace": store,
                "row_kind": "repository",
                "repository": store,
                "store": store,
                "id_seed": src.namespace,
                "trunk_namespace": src.namespace,
            },
            {
                **row,
                "namespace": src.namespace,
                "row_kind": "member",
                "repository": store,
                "store": "",
                "pinned": 1,
            },
            {
                **row,
                "namespace": moves.namespace,
                "row_kind": "member",
                "repository": store,
                "store": store,
            },
        ],
    )
    assert await repo_registry.read_stores()
    id_seed.reset()
    await _build_full(repo, src, main_sha)
    await store_publish.publish(org, src.namespace, full=True)
    await _build_full(repo, moves, feat_sha)
    yield Fence(repo, org, store, work, src, moves, get_client())
    stores.set_store_rows([])
    id_seed.reset()
    for table in ("loom.code_chunks", "loom.code_chunk_members"):
        for ns in (store, src.namespace, moves.namespace):
            await get_client().execute(
                f"ALTER TABLE {table} DELETE WHERE org = {{o:String}} AND namespace = {{n:String}} SETTINGS mutations_sync = 1",
                {"o": org, "n": ns},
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


async def _pass(f: Fence, cfg: Any | None = None) -> Any:
    from server.code.app.index import ingest_pass

    cfg = cfg or f.moves
    return await asyncio.wait_for(ingest_pass.run_pass(cfg.org, cfg.namespace), 120)


async def _fenced_pass(f: Fence, tag: str) -> None:
    """A pass of the member while a toggle holds its entry lease: it reports the lease and
    writes nothing of the commit, to the member's own rows or its member rows."""
    out = await _pass(f)
    ns = f.moves.namespace
    assert (f.org, ns) in out.unserved, f"the pass ran under a lease the toggle holds: {out!r}"
    written = await _paths(f, ns, "loom.code_chunks") | await _paths(
        f, ns, "loom.code_chunk_members"
    )
    assert f"src/fresh_{tag}.py" not in written


async def _paths(f: Fence, ns: str, table: str) -> set[str]:
    rows = await f.ch.query_all(
        f"SELECT path FROM {table} FINAL WHERE org = {{o:String}} AND namespace = {{n:String}}"
        " AND tombstoned_at IS NULL",
        {"o": f.org, "n": ns},
    )
    return {str(r["path"]) for r in rows}


async def _own(f: Fence, ns: str) -> set[tuple[str, str]]:
    rows = await f.ch.query_all(
        "SELECT path, chunk_id FROM loom.code_chunks FINAL WHERE org = {o:String}"
        " AND namespace = {n:String} AND tombstoned_at IS NULL",
        {"o": f.org, "n": ns},
    )
    return {(str(r["path"]), str(r["chunk_id"])) for r in rows}


async def _named(f: Fence, ns: str) -> set[tuple[str, str]]:
    rows = await f.ch.query_all(
        "SELECT path, chunk_id FROM loom.code_chunk_members FINAL WHERE org = {o:String}"
        " AND namespace = {n:String} AND tombstoned_at IS NULL",
        {"o": f.org, "n": ns},
    )
    return {(str(r["path"]), str(r["chunk_id"])) for r in rows}


async def _greps(f: Fence, ns: str, needle: str) -> list[str]:
    from server.code.api.models_grep import CodeGrepInput
    from server.code.app.grep import handle_code_grep

    out = await handle_code_grep(
        CodeGrepInput(org=f.org, namespace=ns, pattern=needle, include_lessons=False)
    )
    return sorted({m["path"] for m in out.matches})


async def _settle(f: Fence, tag: str, *, pinned: bool) -> None:
    """Passes until the commit of `tag` is indexed (a pass that skipped the member is the
    worker's next tick), then the write is whole and read."""
    path = f"src/fresh_{tag}.py"
    for _ in range(4):
        await _pass(f)
        held = await _paths(
            f, f.moves.namespace, "loom.code_chunks" if pinned else "loom.code_chunk_members"
        )
        if path in held:
            break
    own, named = await _own(f, f.moves.namespace), await _named(f, f.moves.namespace)
    assert path in {p for p, _ in (own if pinned else named)}, (
        "the write is in no row of the member"
    )
    if pinned:
        assert own == named, "the member rows are not the own rows"
    else:
        assert own == set(), "the member kept rows of its own"
    assert await _greps(f, f.moves.namespace, "fencenugget" + tag) == [path]


async def test_a_pin_held_between_its_copy_and_its_switch_loses_no_write(
    fence: Fence, monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.code.app.index.store_control.keeper import pin as store_pin

    f = fence
    ns = f.moves.namespace
    reached, go = asyncio.Event(), asyncio.Event()
    real_switch = store_pin._switch

    async def held_switch(*a: Any, **kw: Any) -> int:
        reached.set()
        await go.wait()
        return await real_switch(*a, **kw)

    monkeypatch.setattr(store_pin, "_switch", held_switch)
    pinning = asyncio.create_task(store_pin.pin(f.org, ns, repo=f.repo))
    await asyncio.wait_for(reached.wait(), 60)
    # The copy is done, the switch not: a commit arrives and a pass of the branch runs.
    _git(f.work, "checkout", "-q", "moves")
    _commit(f.work, _fresh_file("a"))
    await _fenced_pass(f, "a")
    go.set()
    assert await asyncio.wait_for(pinning, 120) == "pinned"
    await _settle(f, "a", pinned=True)


async def test_an_unpin_switched_but_not_settled_loses_no_write_of_a_pass_that_starts(
    fence: Fence, monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.code.app.index import repo_registry
    from server.code.app.index.store_control.keeper import pin as store_pin
    from server.code.domain.index import stores

    f = fence
    ns = f.moves.namespace
    assert await store_pin.pin(f.org, ns, repo=f.repo) == "pinned"
    reached, go = asyncio.Event(), asyncio.Event()
    real_reached = store_fleet.reached
    first = True

    async def held_reached(*a: Any, **kw: Any) -> bool:
        # the unpin's wait for the fleet to report the switch's revision: held until the pass ran
        nonlocal first
        if first:
            first = False
            reached.set()
            await go.wait()
        return await real_reached(*a, **kw)

    real_read = repo_registry.read_registry

    async def stale_read(*a: Any, **kw: Any) -> bool:
        return True  # this process has not read the switch yet

    monkeypatch.setattr(store_fleet, "reached", held_reached)
    monkeypatch.setattr(repo_registry, "read_registry", stale_read)
    unpinning = asyncio.create_task(store_pin.unpin(f.org, ns, repo=f.repo))
    await asyncio.wait_for(reached.wait(), 60)
    assert stores.is_pinned(f.org, ns), "this process still maps the member as pinned"
    _git(f.work, "checkout", "-q", "moves")
    _commit(f.work, _fresh_file("b"))
    await _fenced_pass(f, "b")  # a pass beginning under the mapping the switch replaced
    go.set()
    assert await asyncio.wait_for(unpinning, 120) == "unpinned"
    monkeypatch.setattr(repo_registry, "read_registry", real_read)
    assert await real_read()
    await _settle(f, "b", pinned=False)


async def test_an_unpin_waits_for_a_pass_that_began_under_the_pinned_mapping(
    fence: Fence, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The pass began before the switch and its process has not read it: it ingests into
    own rows, and the fleet reads the switch while it is still to publish. An unpin that
    drops the own rows then leaves the write in no row."""
    from server.code.app.index import gitrepo, repo_registry, store_publish
    from server.code.app.index.store_control.keeper import pin as store_pin

    f = fence
    ns = f.moves.namespace
    assert await store_pin.pin(f.org, ns, repo=f.repo) == "pinned"
    _git(f.work, "checkout", "-q", "moves")
    _commit(f.work, _fresh_file("c"))
    at_start, start_go = asyncio.Event(), asyncio.Event()
    at_publish, publish_go = asyncio.Event(), asyncio.Event()
    real_head, real_publish, real_read = (
        gitrepo.head_sha,
        store_publish.publish,
        repo_registry.read_registry,
    )
    held_start = False

    async def held_head(*a: Any, **kw: Any) -> str:
        nonlocal held_start
        if not held_start:
            held_start = True
            at_start.set()
            await start_go.wait()
        return await real_head(*a, **kw)

    async def held_publish(*a: Any, **kw: Any) -> Any:
        at_publish.set()
        await publish_go.wait()
        return await real_publish(*a, **kw)

    async def stale_read(*a: Any, **kw: Any) -> bool:
        return True  # this process has not read the switch yet

    adopted = False
    monkeypatch.setattr(store_fleet, "reached", fleet_fakes.reached(lambda: adopted))
    monkeypatch.setattr(gitrepo, "head_sha", held_head)
    monkeypatch.setattr(store_publish, "publish", held_publish)
    monkeypatch.setattr(repo_registry, "read_registry", stale_read)
    running = asyncio.create_task(_pass(f))
    await asyncio.wait_for(at_start.wait(), 60)
    first = asyncio.create_task(store_pin.unpin(f.org, ns, repo=f.repo))
    await asyncio.sleep(2.0)  # without the fence: checked, switched, waiting for the fleet
    start_go.set()
    await asyncio.wait_for(at_publish.wait(), 60)  # ingested into own rows, publish to come
    assert "src/fresh_c.py" in await _paths(f, ns, "loom.code_chunks")
    adopted = True  # every live process has read the switch
    second = asyncio.create_task(store_pin.unpin(f.org, ns, repo=f.repo))
    await asyncio.sleep(2.0)  # without the fence: the own rows are dropped now
    publish_go.set()
    await asyncio.wait_for(running, 120)
    await asyncio.wait_for(asyncio.gather(first, second), 120)
    monkeypatch.setattr(repo_registry, "read_registry", real_read)
    assert await real_read()
    assert await store_pin.unpin(f.org, ns, repo=f.repo) == "unpinned"
    await _settle(f, "c", pinned=False)


async def test_a_pass_holds_the_lease_of_a_store_member_only_and_lets_its_own_seed_copy_through(
    fence: Fence,
) -> None:
    from server.code.app.index import entry_lock
    from server.code.app.index.store_control.keeper import fence as entry_fence
    from server.core import leases

    f = fence
    ns = f.moves.namespace
    assert entry_fence.is_member(f.org, ns)
    assert not entry_fence.is_member(f.org, "code-no-store")
    lease = entry_lock.entry_lease_name(f.org, ns)
    assert not await leases.has_live_holder(lease)
    async with entry_fence.pass_holds() as holds:
        assert await holds.take(f.org, ns)
        assert await leases.has_live_holder(lease)
        # the seed copy of the pass takes the entry's lock through `entry_lock`
        async with entry_lock.entry_lock(f.org, ns, wait=False):
            pass
        assert await leases.has_live_holder(lease)
        # no other holder is let in: a toggle waits, a second pass skips
        with pytest.raises(Exception, match="retry"):
            async with entry_fence.fenced(f.org, ns, wait_s=0.0):
                raise AssertionError("the toggle took a lease a pass holds")
        async with entry_fence.pass_holds() as other:
            assert not await other.take(f.org, ns)
    assert not await leases.has_live_holder(lease)
    async with entry_fence.fenced(f.org, ns, wait_s=0.0):
        assert await leases.has_live_holder(lease)
    assert not await leases.has_live_holder(lease)


async def test_a_withdrawal_and_a_pending_unpin_wait_for_a_pass_that_holds_the_member(
    fence: Fence, monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.code.app.index.store_control.keeper import fence as entry_fence
    from server.code.app.index.store_control.keeper import pin as store_pin
    from server.code.app.index.store_control.keeper import state as store_state
    from server.code.app.index.store_control.keeper.registry import Change, locate, mutate, write
    from server.code.store.index.store_control import StoreKey
    from server.core.errors import OverloadedError
    from server.settings import settings

    f = fence
    ns = f.moves.namespace
    assert await store_pin.pin(f.org, ns, repo=f.repo) == "pinned"
    monkeypatch.setattr(settings, "code_repos_refresh_seconds", 0)
    async with entry_fence.pass_holds() as holds:
        assert await holds.take(f.org, ns)
        with pytest.raises(OverloadedError):
            await membership.withdraw_member(f.org, ns, repo=f.repo)
        assert await _named(f, ns), "the withdrawal released rows under a pass"
        # a pending unpin is not the resume's to finish while the pass holds the entry
        sk = await locate(f.repo, f.org, ns)
        assert sk is not None

        async def switched(cur: StoreKey | None) -> Change[None]:
            assert cur is not None
            body = store_state.edited(cur.body)
            body["members"][ns]["toggle"] = {
                "kind": store_state.UNPIN,
                "phase": store_state.SWITCHED,
                "store": f.store,
                "rev": cur.rev + 1,
            }
            return write(body, None)

        await mutate(f.repo, sk.key, switched)
        waiting = [p for p in await store_pin.resume_pending(f.repo) if p[0] == f.org]
        assert waiting == [(f.org, ns)]
    # the pass has let go: the fleet has read the switch (the fixture's answer), so the
    # pending unpin finishes and its toggle is gone from the document
    assert [p for p in await store_pin.resume_pending(f.repo) if p[0] == f.org] == []
    sk = await locate(f.repo, f.org, ns)
    assert sk is not None and store_state.toggle_of(sk.body, ns) is None
    assert await membership.withdraw_member(f.org, ns, repo=f.repo) >= 0
    assert await _named(f, ns) == set()

"""A member added while its repository was not open joins the store once it is (real ClickHouse, real git).

A branch added under `approval` is a member of the repository's store with `store=''` and no
pin: content of its own, no member row. When the repository opens (the access change makes
every index of it org-readable) the pinned source publishes by itself; the unpinned sibling
is in neither sweep set and `unpin` answers at once, so the sweep turns it into a store reader with the mechanisms a pin and an unpin are: pin, publish,
unpin, the state row `store_join` marking the member this path pinned.

A. an approval repository with a source and one sibling; the access goes open; one sweep:
   the store holds the sibling's content, the sibling reads through it with no rows of its
   own, the source is published, every read answers as before, and `store_shared` is true;
B. a branch added after the access change, on a source that has an approval-era member row,
   forms or joins the store (no second store), and the sweep brings the approval-era sibling
   in beside it;
C. an ingest pass of the sibling racing the join (a commit arrives while the member is
   pinned and published): its write is in the member rows and the sibling's reads find it.
"""

from __future__ import annotations

import asyncio
import os
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest

from server.code.app.index.store_control import rows as selectors
from server.code.app.index.store_control.keeper import fleet as store_fleet
from server.code.app.index.store_control.keeper import registry
from tests.integration import _store_fleet_fakes as fleet_fakes
from tests.integration._resources import unique_org
from tests.integration._store_registry import registry_rows
from tests.unit.code_fixtures import repo_config

pytestmark = pytest.mark.asyncio

_BASE = {
    "src/lib.py": b"def helper():\n    return 'joinhelper'\n\n\ndef other():\n    return 2\n",
    "src/a.py": b"from lib import helper\n\n\ndef run_a():\n    return helper()\n",
    "src/keep.py": b"def keep_me():\n    return 'joinkeep'\n",
}
_FEAT = {"src/changed.py": b"def changed():\n    return other('joinchanged')\n"}
_NEEDLES = ("joinhelper", "joinkeep", "joinchanged", "joinfresh")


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


@dataclass
class World:
    repo: Any
    org: str
    work: Path
    src: Any
    sib: Any
    feat_sha: str
    main_sha: str
    gate: dict[str, bool]
    ch: Any

    def open(self) -> None:
        """The access change: every index of the repository is org-readable now."""
        self.gate["open"] = True


@pytest.fixture
async def world(ch_client: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Any:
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
    embedder = FakeNGramEmbedder(dim=settings.embedding_dim)
    monkeypatch.setattr("server.embedding.embedder.get_embedder", lambda: embedder)
    monkeypatch.setattr(settings, "code_scip_lock_dir", str(tmp_path / "locks"))
    monkeypatch.setattr(settings, "code_intel_enabled", True)
    monkeypatch.setattr(settings, "code_store_intent_grace_seconds", 0)
    monkeypatch.setattr(settings, "code_store_lease_wait_seconds", 60.0)
    monkeypatch.setattr(settings, "code_repos_refresh_seconds", 0)
    org, tag = unique_org("join"), os.urandom(4).hex()

    def entry(name: str, branch: str) -> Any:
        return repo_config(
            org=org,
            namespace=f"code-{name}-{tag}",
            repo="example/joined",
            git_dir=str(work / ".git"),
            git_branch=branch,
            path_prefixes=("src/",),
            source="registry",
        )

    src, sib = entry("src", "main"), entry("sib", "feat")
    monkeypatch.setattr("server.code.domain.index.repos.configured_repos", lambda: [src, sib])
    gate = {"open": False}

    async def eligible(_org: str, _ns: str) -> bool:
        return gate["open"]

    monkeypatch.setattr(content_store, "member_eligible", eligible)
    monkeypatch.setattr(store_fleet, "reached", fleet_fakes.reached(True))
    monkeypatch.setattr(store_fleet, "fleet_reads_stores", fleet_fakes.reads(True))
    id_seed.reset()
    stores.reset_for_tests()
    main_sha = _commit(work, _BASE)
    _git(work, "checkout", "-q", "-b", "feat")
    feat_sha = _commit(work, _FEAT)
    _git(work, "checkout", "-q", "main")
    assert await repo_registry.read_stores()
    w = World(CodeRepo(), org, work, src, sib, feat_sha, main_sha, gate, get_client())
    yield w
    store = stores.membership(org, src.namespace)
    stores.set_store_rows([])
    id_seed.reset()
    for table in ("loom.code_chunks", "loom.code_chunk_members"):
        for ns in (store, src.namespace, sib.namespace):
            if ns:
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


async def _approval_repository(w: World) -> str:
    """The repository as `code.repo.add_branch` leaves it under `approval`: the first extra
    branch creates the store with the source a pinned member, the branch joins it with
    content of its own (not org-readable), both indexed."""
    from server.code.app import repo_admin

    await repo_admin._ensure_store(w.org, w.src, join_policy="approval")
    store = await repo_admin._join_store(
        w.org, w.src.namespace, w.sib.namespace, org_readable=False
    )
    assert store == ""
    await _build_full(w.repo, w.src, w.main_sha)
    await _build_full(w.repo, w.sib, w.feat_sha)
    from server.code.domain.index import stores

    name = stores.membership(w.org, w.src.namespace)
    assert name
    return name


async def _sweep(w: World, store: str) -> Any:
    """The sweep of this store: its pass, then the moves, the publications and the joins."""
    from server.code.app.index import store_sweep

    rows = await registry.registry_rows(w.repo)
    head = selectors.repository_row(rows, w.org, store)
    assert head is not None
    done = await store_sweep.sweep_store(w.org, head, rows, repo=w.repo)
    await store_sweep._moves([done], w.repo)
    return done


async def _ids(w: World, ns: str, table: str) -> set[tuple[str, str]]:
    rows = await w.ch.query_all(
        f"SELECT path, chunk_id FROM {table} FINAL WHERE org = {{o:String}}"
        " AND namespace = {n:String} AND tombstoned_at IS NULL",
        {"o": w.org, "n": ns},
    )
    return {(str(r["path"]), str(r["chunk_id"])) for r in rows}


async def _own(w: World, ns: str) -> set[tuple[str, str]]:
    return await _ids(w, ns, "loom.code_chunks")


async def _named(w: World, ns: str) -> set[tuple[str, str]]:
    return await _ids(w, ns, "loom.code_chunk_members")


async def _reads(w: World, ns: str) -> dict[str, list[str]]:
    from server.code.api.models_grep import CodeGrepInput
    from server.code.app.grep import handle_code_grep

    out = {}
    for needle in _NEEDLES:
        got = await handle_code_grep(
            CodeGrepInput(org=w.org, namespace=ns, pattern=needle, include_lessons=False)
        )
        out[needle] = sorted({m["path"] for m in got.matches})
    return out


def _member(w: World, ns: str) -> Any:
    from server.code.domain.index import stores

    m = stores.member(w.org, ns)
    assert m is not None
    return m


async def test_a_sibling_added_under_approval_joins_the_store_when_the_repository_opens(
    world: World,
) -> None:
    from server.code.domain.index import stores

    w = world
    store = await _approval_repository(w)
    sib_own = await _own(w, w.sib.namespace)
    assert sib_own and await _named(w, w.sib.namespace) == set()
    src_before, sib_before = await _reads(w, w.src.namespace), await _reads(w, w.sib.namespace)
    assert src_before["joinhelper"] and sib_before["joinchanged"]

    # Still approval: the sweep has nothing to do for either member.
    await _sweep(w, store)
    assert await _named(w, w.sib.namespace) == set() and not _member(w, w.sib.namespace).store

    w.open()
    done = await _sweep(w, store)
    assert done.join == [w.sib.namespace]
    sib = _member(w, w.sib.namespace)
    assert (sib.store, sib.pinned) == (store, False)
    assert stores.store_share(w.org, w.sib.namespace, org_readable=True, join_policy="open")[0]
    # The store holds the sibling's content, its own rows are gone, nothing is left marked.
    assert await _own(w, w.sib.namespace) == set()
    assert await _named(w, w.sib.namespace) == sib_own
    sibling = next(r for r in await registry_rows(w.repo) if r["namespace"] == w.sib.namespace)
    assert not sibling["joining"], "the join mark is cleared"
    # The source published beside it.
    assert await _named(w, w.src.namespace) == await _own(w, w.src.namespace)
    assert await _reads(w, w.src.namespace) == src_before
    assert await _reads(w, w.sib.namespace) == sib_before
    # Idempotent: the next pass has nothing owed.
    again = await _sweep(w, store)
    assert again.join == [] and await _own(w, w.sib.namespace) == set()


async def test_a_branch_added_after_the_access_change_joins_the_store_and_the_old_one_follows(
    world: World,
) -> None:
    from server.code.app import repo_admin

    w = world
    store = await _approval_repository(w)
    sib_before = await _reads(w, w.sib.namespace)
    w.open()
    # `add_branch` on the source, whose approval-era row names the store: no second store.
    await repo_admin._ensure_store(w.org, w.src, join_policy="open")
    rows = await registry_rows(w.repo)
    mine = [
        r for r in rows if r["org"] == w.org and r["row_kind"] == "repository" and r.get("active")
    ]
    assert [r["namespace"] for r in mine] == [store]
    late = f"{w.sib.namespace}-late"
    assert await repo_admin._join_store(w.org, w.src.namespace, late, org_readable=True) == store
    assert (_member(w, late).store, _member(w, late).pinned) == (store, False)
    # The sweep brings the approval-era sibling in beside it.
    await _sweep(w, store)
    sib = _member(w, w.sib.namespace)
    assert (sib.store, sib.pinned) == (store, False)
    assert await _own(w, w.sib.namespace) == set() and await _named(w, w.sib.namespace)
    assert await _reads(w, w.sib.namespace) == sib_before


async def test_an_ingest_pass_racing_the_join_loses_no_write(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.code.app.index import ingest_pass, store_publish

    w = world
    store = await _approval_repository(w)
    w.open()
    held, release = asyncio.Event(), asyncio.Event()
    real = store_publish.publish

    async def gated(org: str, ns: str, *a: Any, **k: Any) -> Any:
        out = await real(org, ns, *a, **k)
        if ns == w.sib.namespace and not held.is_set():
            held.set()  # the sibling is pinned and published: a commit arrives now
            await release.wait()
        return out

    monkeypatch.setattr(store_publish, "publish", gated)
    sweep = asyncio.create_task(_sweep(w, store))
    await asyncio.wait_for(held.wait(), 120)
    _git(w.work, "checkout", "-q", "feat")
    _commit(w.work, {"src/fresh.py": b"def fresh():\n    return 'joinfresh'\n"})
    _git(w.work, "checkout", "-q", "main")
    racing = asyncio.create_task(ingest_pass.run_pass(w.org, w.sib.namespace))
    await asyncio.sleep(1.0)
    release.set()
    await asyncio.wait_for(sweep, 180)
    await asyncio.wait_for(racing, 120)
    # A pass the join held up is the worker's next tick.
    for _ in range(4):
        sib = _member(w, w.sib.namespace)
        if (
            not sib.pinned
            and sib.store
            and "src/fresh.py" in {p for p, _ in await _named(w, w.sib.namespace)}
        ):
            break
        await ingest_pass.run_pass(w.org, w.sib.namespace)
        await _sweep(w, store)
    sib = _member(w, w.sib.namespace)
    assert (sib.store, sib.pinned) == (store, False)
    assert await _own(w, w.sib.namespace) == set()
    assert "src/fresh.py" in {p for p, _ in await _named(w, w.sib.namespace)}
    assert (await _reads(w, w.sib.namespace))["joinfresh"] == ["src/fresh.py"]


async def test_a_branch_joined_after_its_head_was_recorded_reads_settled(world: World) -> None:
    """The join republishes the member's rows at a version past its recorded head. Rows an
    unchanged file's chunks keep their original commit, which is not the head's; they hold
    what the head's tree holds, so the branch is settled, while a commit that writes a chunk
    at a commit that is neither the head nor its file's is not."""
    from server.code.app.index import gitrepo
    from server.code.app.index.ingest import ingest_file
    from server.embedding.embedder import get_embedder

    w = world
    store = await _approval_repository(w)
    _git(w.work, "checkout", "-q", "feat")
    head = _commit(w.work, {"src/later.py": b"def later():\n    return 'joinlater'\n"})
    _git(w.work, "checkout", "-q", "main")
    model = get_embedder().model_name
    for edges_only in (False, True):
        await ingest_file(
            w.repo,
            w.org,
            w.sib.namespace,
            path="src/later.py",
            source=await gitrepo.show_file(w.sib.git_dir, head, "src/later.py"),
            commit_sha=head,
            embedding_model=model,
            embedder=get_embedder(),
            edges_only=edges_only,
        )
    await w.repo.set_state(w.org, w.sib.namespace, "git_head", head)
    assert not await w.repo.rows_after_head(w.org, w.sib.namespace, head, "", model)
    w.open()
    await _sweep(w, store)
    sib = _member(w, w.sib.namespace)
    assert (sib.store, sib.pinned) == (store, False)
    members = await w.ch.query_all(
        "SELECT DISTINCT indexed_commit FROM loom.code_chunk_members FINAL"
        " WHERE org = {o:String} AND namespace = {n:String} AND tombstoned_at IS NULL",
        {"o": w.org, "n": w.sib.namespace},
    )
    assert {str(r["indexed_commit"]) for r in members} - {head}, "the rows predate the head"
    assert not await w.repo.rows_after_head(w.org, w.sib.namespace, head, "", model)
    # An ingest after the head that writes a chunk at another commit still reads unsettled.
    stray = "9" * 40
    await ingest_file(
        w.repo,
        w.org,
        w.sib.namespace,
        path="src/changed.py",
        source=b"def changed():\n    return 'joinchanged2'\n",
        commit_sha=stray,
        embedding_model=model,
        embedder=get_embedder(),
        edges_only=False,
    )
    assert await w.repo.rows_after_head(w.org, w.sib.namespace, head, "", model)

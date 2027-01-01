"""A git lock a stopped fetch or gc left in a mirror no longer stops that mirror's
fetches or gcs for good: with both of the mirror's host locks held, its fetch removes a
git lock older than the fetch timeout, and each fetch or gc job inherits the lock its
caller holds. A younger lock, one a live fetch or gc may hold, and anything outside the
mirror stay. The `.keep` a stopped fetch left beside its pack goes the same way, and the
next gc merges the pack. A round cancelled once it holds a host lock leaves it free."""

from __future__ import annotations

import asyncio
import fcntl
import logging
import os
import re
import signal
import subprocess
import tempfile
import time
from collections.abc import Callable, Coroutine
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

import pytest

from server.code.app.index import gitrepo, mirror_locks, mirrors, pass_fetch, sandbox
from server.code.app.index.compiler_tier import SHARED_PACK_KEEP
from server.code.app.index.mirror_locks import fetch_lock, fetch_lock_path, gc_lock_path
from server.code.app.index.pass_budget import CodeIngestResult
from server.code.domain.index import tier_health
from server.settings import settings
from tests.unit.code_fixtures import repo_config
from tests.unit.git_repo import git

PR = 7
PR_HEAD_LOCK = f"refs/pull/{PR}/head.lock"


@dataclass
class _World:
    root: Path
    src: Path
    mirror: Path
    cfg: Any
    main: str  # the source's main, one commit past the mirror's
    head: str  # the source's refs/pull/7/head, which the mirror lacks

    @property
    def git_dir(self) -> str:
        return str(self.mirror)


def _commit(repo: Path, name: str) -> str:
    (repo / name).write_text(f"{name}\n")
    git(repo, "add", name)
    git(repo, "commit", "-qm", name)
    return git(repo, "rev-parse", "HEAD").strip()


@pytest.fixture
def world(tmp_path: Path) -> _World:
    """A source with a PR head, and a bare mirror cloned before main moved on."""
    src = tmp_path / "src"
    src.mkdir()
    git(src, "init", "-q", "-b", "main")
    _commit(src, "a.txt")
    mirror = tmp_path / "o__r.git"
    git(tmp_path, "clone", "-q", "--bare", str(src), str(mirror))
    main = _commit(src, "b.txt")
    git(src, "checkout", "-q", "-b", "pr")
    head = _commit(src, "c.txt")
    git(src, "update-ref", f"refs/pull/{PR}/head", head)
    git(src, "checkout", "-q", "main")
    cfg = repo_config(git_dir=str(mirror), git_remote=str(src), git_branch="main")
    return _World(tmp_path, src, mirror, cfg, main, head)


def _aged(path: Path, *, stale: bool = True) -> Path:
    """`path` made older than the fetch timeout, or a minute younger."""
    bound = float(settings.code_git_fetch_timeout_s)
    at = time.time() - (bound + 1 if stale else bound - 60)
    os.utime(path, (at, at), follow_symlinks=False)
    return path


def _lock(path: Path, *, stale: bool = True) -> Path:
    """An empty git lock file at `path`, as a fetch stopped before writing it leaves:
    older than the fetch timeout, or a minute younger."""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("")
    return _aged(path, stale=stale)


def _keep(path: Path, text: str = "fetch-pack 7 on h\n", *, stale: bool = True) -> Path:
    """A pack `.keep` at `path` reading `text`: by default, what git's fetch writes."""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    return _aged(path, stale=stale)


def _killed_fetch(git_dir: Path, remote: Path, ref: str) -> Path:
    """The pack `.keep` a fetch of `ref` into `git_dir`, killed before it moved the ref,
    left. Git stores what a fetch receives as a pack kept by `fetch-pack <pid> on <host>`
    and removes the `.keep` once the refs moved; a `reference-transaction` hook (git 2.28
    on) kills the fetch there."""
    before = _rev(git_dir, ref)
    with tempfile.TemporaryDirectory() as hooks:
        hook = Path(hooks, "reference-transaction")
        hook.write_text("#!/bin/sh\nread line\nkill -9 $PPID\n")
        hook.chmod(0o755)
        done = subprocess.run(
            ["git", "--git-dir", str(git_dir), "-c", "fetch.unpackLimit=1",
             "-c", f"core.hooksPath={hooks}", "fetch", "-q", str(remote), f"+{ref}:{ref}"],
            capture_output=True,
        )  # fmt: skip
    assert done.returncode == -signal.SIGKILL, done.stderr
    assert _rev(git_dir, ref) == before
    (keep,) = (git_dir / "objects" / "pack").glob("pack-*.keep")
    assert re.fullmatch(rb"fetch-pack \d+ on [^\n]+\n", keep.read_bytes())
    return keep


def _rev(git_dir: Path, ref: str) -> str:
    out = subprocess.run(
        ["git", "--git-dir", str(git_dir), "rev-parse", "--verify", "-q", ref],
        capture_output=True,
        text=True,
    )
    return out.stdout.strip()


def _ref(world: _World, ref: str) -> str:
    return _rev(world.mirror, ref)


def _held(path: str) -> int:
    """`path` locked by what the test stands for: another process of the host."""
    fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    return fd


def _removals(caplog: pytest.LogCaptureFixture) -> list[str]:
    return [r.getMessage() for r in caplog.records if "removed git lock" in r.getMessage()]


class _Published:
    """The refs the ingest pass left in the store, and every read of them."""

    def __init__(self, world: _World) -> None:
        self.world = world
        self.reads: list[str] = []

    async def get_state(self, org: str, ns: str, key: str) -> str:
        self.reads.append(key)
        return self.world.main if key == "clone_head" else ""

    async def open_pr_heads(self, org: str, ns: str, **_: Any) -> dict[int, str]:
        self.reads.append("open_pr_heads")
        return {PR: self.world.head}


def _host(monkeypatch: pytest.MonkeyPatch, world: _World) -> _Published:
    """The host loop over `world`'s mirror alone: no clone, sweep or ledger merges."""
    from server.code.domain.index import repos
    from server.code.store import index as store

    published = _Published(world)
    monkeypatch.setattr(repos, "configured_repos", lambda: [world.cfg])
    monkeypatch.setattr(store, "CodeRepo", lambda: published)
    monkeypatch.setattr(mirrors, "_clone_candidates", AsyncMock(return_value=[]))
    for name in ("restrict_if_restricted", "_merge_page", "sweep", "sweep_caches"):
        monkeypatch.setattr(mirrors, name, AsyncMock())
    monkeypatch.setattr(mirrors, "_publish_mirror_bytes", AsyncMock())
    monkeypatch.setattr(settings, "code_mirror_fetch_interval_s", 300.0)
    monkeypatch.setattr(settings, "code_mirror_gc_interval_h", 0)
    return published


# ---------------------------------------------------------------------------
# The judge: a stale lock goes, a young one stays
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_ref_lock_a_stopped_fetch_left_is_removed_and_the_pr_head_updates(
    world: _World, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An empty refs/pull/7/head.lock a stopped fetch left made every later fetch of
    that head fail with 'cannot lock ref'. The host loop removes it under the mirror's
    fetch and gc locks, and reads nothing more from the store."""
    published = _host(monkeypatch, world)
    lock = _lock(world.mirror / PR_HEAD_LOCK)
    caplog.set_level(logging.WARNING, logger="loom.code_index.git_locks")
    await mirrors.host_round()
    assert not lock.exists()
    assert _ref(world, f"refs/pull/{PR}/head") == world.head
    assert _ref(world, "refs/heads/main") == world.main
    (message,) = _removals(caplog)
    assert str(lock) in message
    assert f"past the {float(settings.code_git_fetch_timeout_s):.0f} s bound" in message
    assert sorted(published.reads) == ["clone_head", "open_pr_heads"]


@pytest.mark.asyncio
async def test_a_lock_younger_than_the_fetch_timeout_stays_and_the_fetch_records_git_lock(
    world: _World,
) -> None:
    lock = _lock(world.mirror / "refs" / "heads" / "main.lock", stale=False)
    result = CodeIngestResult()
    assert not await pass_fetch.fetch_entry(world.cfg, world.git_dir, AsyncMock(), result)
    assert lock.exists() and _ref(world, "refs/heads/main") != world.main
    error = result.tier_outcomes[("o", "code-x", "fetch")]
    assert tier_health.classify(error) == "git_lock" and "main.lock" in error


@pytest.mark.asyncio
async def test_while_a_gc_runs_nothing_is_judged_and_the_fetch_runs(world: _World) -> None:
    other = _lock(world.mirror / "refs" / "heads" / "other.lock")
    keep = _keep(world.mirror / "objects" / "pack" / "pack-a.keep")
    gc = _held(gc_lock_path(world.git_dir))
    try:
        async with fetch_lock(world.git_dir):
            await gitrepo.fetch(world.git_dir, str(world.src), "main")
    finally:
        os.close(gc)
    assert other.exists() and keep.exists() and _ref(world, "refs/heads/main") == world.main


@pytest.mark.asyncio
async def test_a_lock_the_host_cannot_remove_stays_and_the_round_goes_on(
    world: _World, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A read-only mount or a directory without write access refuses the unlink: the lock
    and the fetch's `.keep` are logged and left, the fetch fails on the lock as before, and
    the round still sweeps."""
    _host(monkeypatch, world)
    sweep = AsyncMock()
    monkeypatch.setattr(mirrors, "sweep", sweep)
    lock = _lock(world.mirror / PR_HEAD_LOCK)
    keep = _keep(world.mirror / "objects" / "pack" / "pack-a.keep")
    unlink = os.unlink

    def refused(path: Any, *, dir_fd: int | None = None) -> None:
        if dir_fd is not None and str(path).endswith((".lock", ".keep")):
            raise PermissionError(13, "Permission denied")
        unlink(path, dir_fd=dir_fd)

    monkeypatch.setattr(os, "unlink", refused)
    caplog.set_level(logging.WARNING, logger="loom.code_index.git_locks")
    await mirrors.host_round()
    assert lock.exists() and not _ref(world, f"refs/pull/{PR}/head")
    assert any(f"git lock {lock} not removed" in m for m in caplog.messages)
    assert keep.exists()
    assert any(f"pack keep {keep} of fetch-pack 7 on h not removed" in m for m in caplog.messages)
    sweep.assert_awaited_once()


# ---------------------------------------------------------------------------
# A live fetch keeps the mirror: the job inherits the lock, an orphan keeps it
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_fetch_job_inherits_the_fetch_lock_its_caller_holds(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Only a fetch into the held mirror gets it: not an ls-remote, which writes no ref,
    and not a fetch outside the block."""
    spawn = asyncio.create_subprocess_exec
    started: list[tuple[str, list[int], bool]] = []
    timeout = sandbox._timeout()

    async def spawned(*argv: Any, **kw: Any) -> Any:
        if command := next((a for a in argv if a in {"fetch", "ls-remote"}), ""):
            fds = [os.fstat(fd).st_ino for fd in kw.get("pass_fds", ())]
            started.append((command, fds, timeout is not None and timeout in argv))
        return await spawn(*argv, **kw)

    monkeypatch.setattr(asyncio, "create_subprocess_exec", spawned)
    async with fetch_lock(world.git_dir):
        lock = os.stat(fetch_lock_path(world.git_dir)).st_ino
        await gitrepo.remote_branches(world.git_dir, str(world.src))
        await gitrepo.fetch_pull_heads(world.git_dir, str(world.src), [PR])
    await gitrepo.fetch(world.git_dir, str(world.src), "main")
    # The fetch that holds the lock ends itself past its timeout if its worker is gone.
    bounded = timeout is not None
    assert started == [("ls-remote", [], False), ("fetch", [lock], bounded), ("fetch", [], False)]
    assert _ref(world, f"refs/pull/{PR}/head") == world.head


def _orphan(world: _World) -> subprocess.Popen[bytes]:
    """A fetch job that holds the mirror's fetch lock after its worker closed its copy,
    as one a killed worker left behind would: a process waiting on its stdin."""
    fd = _held(fetch_lock_path(world.git_dir))
    try:
        return subprocess.Popen(["cat"], stdin=subprocess.PIPE, pass_fds=(fd,))
    finally:
        os.close(fd)


@pytest.mark.asyncio
async def test_a_fetch_that_outlived_its_worker_keeps_the_mirror_until_it_exits(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    _host(monkeypatch, world)
    lock = _lock(world.mirror / PR_HEAD_LOCK)
    orphan = _orphan(world)
    try:
        await mirrors.host_round()
        assert lock.exists() and _ref(world, "refs/heads/main") != world.main
    finally:
        orphan.kill()
        orphan.wait()
        assert orphan.stdin is not None
        orphan.stdin.close()
    await mirrors.host_round()
    assert not lock.exists() and _ref(world, f"refs/pull/{PR}/head") == world.head


@pytest.mark.asyncio
async def test_a_cancelled_fetch_leaves_the_gc_lock_free(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A pass deadline can cancel a fetch right after its judge takes the gc lock: the
    descriptor is closed, so the host loop's gc and the next fetch's judge still take
    it."""
    task: asyncio.Task[None] | None = None
    take = mirror_locks.try_lock

    def cancelled_once_taken(path: str) -> int | None:
        fd = take(path)
        assert task is not None
        task.get_loop().call_soon_threadsafe(task.cancel)
        return fd

    async def fetch() -> None:
        async with fetch_lock(world.git_dir):
            pass

    monkeypatch.setattr(mirror_locks, "try_lock", cancelled_once_taken)
    task = asyncio.create_task(fetch())
    with pytest.raises(asyncio.CancelledError):
        await task
    fd = take(gc_lock_path(world.git_dir))
    assert fd is not None
    os.close(fd)


@pytest.mark.asyncio
@pytest.mark.parametrize("lock", [".fetch-lock", ".gc-lock", ".sweep-lock"])
async def test_a_cancelled_host_round_leaves_its_host_lock_free(
    world: _World, monkeypatch: pytest.MonkeyPatch, lock: str
) -> None:
    """A shutdown can cancel the host loop right after it takes a host lock: the descriptor
    is closed, so the other processes of the host and this one's own fetches still take the
    lock."""
    task: asyncio.Task[Any] | None = None
    taken: list[str] = []
    take = mirror_locks.try_lock

    def cancelled_once_taken(path: str) -> int | None:
        fd = take(path)
        if path.endswith(lock):
            taken.append(path)
            assert task is not None
            task.get_loop().call_soon_threadsafe(task.cancel)
        return fd

    async def unknown() -> None:
        await asyncio.sleep(0)  # where the cancel lands

    if lock == ".sweep-lock":
        monkeypatch.setattr(settings, "code_self_service_enabled", True)
        monkeypatch.setattr(settings, "code_repos_root", str(world.root))
        monkeypatch.setattr(mirrors, "_named_paths", unknown)
        round_: Callable[[], Coroutine[Any, Any, object]] = mirrors.sweep
    else:
        _host(monkeypatch, world)
        round_ = mirrors.host_round
    monkeypatch.setattr(mirrors, "try_lock", cancelled_once_taken)
    task = asyncio.create_task(round_())
    with pytest.raises(asyncio.CancelledError):
        await task
    (path,) = taken
    fd = mirror_locks.try_lock(path)
    assert fd is not None
    os.close(fd)


# ---------------------------------------------------------------------------
# Nothing outside the mirror, and nothing through a link
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_only_the_mirrors_own_git_locks_go(world: _World, tmp_path: Path) -> None:
    outside = tmp_path / "outside"
    os.symlink(outside, world.mirror / "refs" / "heads" / "out")
    kept = [
        _lock(tmp_path / f"{world.mirror.name}.partial-1-2" / "shallow.lock"),  # a clone's
        _lock(tmp_path / "checkout-code-x" / ".git" / "index.lock"),  # a checkout's
        _lock(tmp_path / "o__s.git" / "packed-refs.lock"),  # a sibling mirror's
        _lock(outside / "x.lock"),  # through refs/heads/out
    ]
    removed = [
        _lock(world.mirror / "packed-refs.lock"),
        _lock(world.mirror / "HEAD.lock"),
        _lock(world.mirror / "config.lock"),
        _lock(world.mirror / "shallow.lock"),
        _lock(world.mirror / "gc.pid.lock"),
        _lock(world.mirror / PR_HEAD_LOCK),
        _lock(world.mirror / "objects" / "info" / "commit-graph.lock"),
        _lock(world.mirror / "objects" / "info" / "commit-graphs" / "commit-graph-chain.lock"),
    ]
    async with fetch_lock(world.git_dir):
        pass
    assert [p for p in kept if not p.exists()] == []
    assert [p for p in removed if p.exists()] == []


@pytest.mark.asyncio
async def test_only_a_stale_fetch_keep_of_the_mirrors_own_packs_goes(
    world: _World, tmp_path: Path
) -> None:
    """Loom's shared-pack `.keep`, an operator's, a push's and anything else that is not
    git's fetch text stay, as do a link and a directory in a `.keep`'s place."""
    packs = world.mirror / "objects" / "pack"
    outside = _keep(tmp_path / "outside.keep")
    os.symlink(outside, packs / "pack-link.keep")
    (packs / "pack-dir.keep").mkdir()
    kept = [
        _keep(packs / "pack-shared.keep", SHARED_PACK_KEEP),
        _keep(packs / "pack-empty.keep", ""),
        _keep(packs / "pack-push.keep", "receive-pack 7 on h\n"),
        _keep(packs / "pack-more.keep", "fetch-pack 7 on h\nmore\n"),
        _keep(packs / "pack-nopid.keep", "fetch-pack x on h\n"),
        _keep(packs / "other.keep"),  # not a pack's
        _keep(world.mirror / "objects" / "pack-a.keep"),  # not in objects/pack
        _keep(tmp_path / "o__s.git" / "objects" / "pack" / "pack-a.keep"),  # a sibling mirror's
        _aged(packs / "pack-link.keep"),
        _aged(packs / "pack-dir.keep"),
        outside,
    ]
    removed = [
        _keep(packs / "pack-a.keep"),
        _keep(packs / "pack-b.keep", "fetch-pack 7 on h"),  # no newline
        _keep(packs / "pack-c.keep", "fetch-pack 123 on build-7.local\n"),
    ]
    async with fetch_lock(world.git_dir):
        pass
    assert [p for p in kept if not p.exists()] == []
    assert [p for p in removed if p.exists()] == []


@pytest.mark.asyncio
async def test_a_fetch_keep_through_a_linked_pack_directory_stays(
    world: _World, tmp_path: Path
) -> None:
    elsewhere = tmp_path / "elsewhere"
    keep = _keep(elsewhere / "pack-a.keep")
    packs = world.mirror / "objects" / "pack"
    packs.rmdir()
    os.symlink(elsewhere, packs)
    async with fetch_lock(world.git_dir):
        pass
    assert keep.exists()


# ---------------------------------------------------------------------------
# The pack a stopped fetch kept
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_pack_a_stopped_fetch_kept_is_unkept_and_the_next_gc_merges_it(
    world: _World, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A fetch killed after it stored its pack and before it moved the refs left the pack
    kept by git's `fetch-pack <pid> on <host>` `.keep`, with its ref locks: no gc ever
    merged that pack. The round's fetch removes the `.keep` with the locks, the fetch points
    main into the pack without downloading it again, and the gc merges it."""
    _host(monkeypatch, world)
    monkeypatch.setattr(settings, "code_mirror_gc_interval_h", 1)
    monkeypatch.setattr(settings, "code_mirror_gc_margin_gb", 0)
    keep = _killed_fetch(world.mirror, world.src, "refs/heads/main")
    for path in [keep, *world.mirror.rglob("*.lock")]:
        _aged(path)
    fetch = keep.read_text().strip()
    pack = keep.with_suffix(".pack")
    low_priority_git = mirrors._low_priority_git
    codes: list[int] = []

    async def gc(git_dir: str, *args: str, hold: Any = ()) -> int:
        codes.append(await low_priority_git(git_dir, *args, hold=hold))
        return codes[-1]

    monkeypatch.setattr(mirrors, "_low_priority_git", gc)
    caplog.set_level(logging.WARNING, logger="loom.code_index.git_locks")
    await mirrors.host_round()
    assert list((world.mirror / "objects" / "pack").glob("*.keep")) == []
    assert _ref(world, "refs/heads/main") == world.main
    assert codes == [0] and not pack.exists()
    git(world.mirror, "fsck", "--connectivity-only")  # raises on a missing object
    (message,) = [m for m in caplog.messages if str(keep) in m]
    bound = float(settings.code_git_fetch_timeout_s)
    assert f"removed pack keep {keep} of {fetch} (" in message
    assert f"past the {bound:.0f} s bound" in message and "pack stays for the next gc" in message


@pytest.mark.asyncio
async def test_a_fetch_keep_younger_than_the_fetch_timeout_stays_with_its_pack(
    world: _World,
) -> None:
    keep = _aged(_killed_fetch(world.mirror, world.src, "refs/heads/main"), stale=False)
    async with fetch_lock(world.git_dir):
        pass
    assert keep.exists() and keep.with_suffix(".pack").exists()


# ---------------------------------------------------------------------------
# The mirror gc
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_commit_graph_lock_a_killed_gc_left_goes_and_the_next_gc_writes_the_graph(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A gc killed while it wrote the commit-graph left objects/info/commit-graph.lock,
    and every later gc exited 128 on it. The round's fetch removes it, and the gc, whose
    job holds the gc lock, writes the graph."""
    _host(monkeypatch, world)
    monkeypatch.setattr(settings, "code_mirror_gc_interval_h", 1)
    monkeypatch.setattr(settings, "code_mirror_gc_margin_gb", 0)
    info = world.mirror / "objects" / "info"
    lock = _lock(info / "commit-graph.lock")
    low_priority_git = mirrors._low_priority_git
    runs: list[tuple[str, bool, int]] = []

    async def gc(git_dir: str, *args: str, hold: Any = ()) -> int:
        held = os.stat(gc_lock_path(world.git_dir)).st_ino
        holds_it = [os.fstat(fd).st_ino for fd in hold] == [held]
        rc = await low_priority_git(git_dir, *args, hold=hold)
        runs.append((args[-3], holds_it, rc))
        return rc

    monkeypatch.setattr(mirrors, "_low_priority_git", gc)
    await mirrors.host_round()
    assert runs == [("gc", True, 0)]
    assert not lock.exists() and (info / "commit-graph").exists()


@pytest.mark.asyncio
async def test_the_judge_reads_the_fetch_timeout_when_it_runs(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The bound is the live LOOM_CODE_GIT_FETCH_TIMEOUT_S, which every fetch runs
    under: a lock past a shorter one goes."""
    lock = _lock(world.mirror / PR_HEAD_LOCK, stale=False)
    keep = _keep(world.mirror / "objects" / "pack" / "pack-a.keep", stale=False)
    monkeypatch.setattr(settings, "code_git_fetch_timeout_s", 60.0)
    async with fetch_lock(world.git_dir):
        pass
    assert not lock.exists() and not keep.exists()

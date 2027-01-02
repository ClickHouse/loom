"""A git lock a stopped pass left in a compiler tier's checkout no longer fails the tier
for good: every pass holds the checkout's lock file, which the git jobs it starts
inherit, and under it removes a git lock older than its git steps' timeout. A younger
lock, one a live git holds, and anything outside the checkout's `.git` stay. A stopped
fetch's `.keep` beside its pack goes the same way. A thread a cut pass left running keeps no
lock. `loom code scip-full` holds the checkout before it resolves it, and a checkout gc that
finds the checkout held skips it quietly."""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import fcntl
import logging
import os
import re
import signal
import subprocess
import sys
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest

from server.cli import code_scip
from server.code.app.index import compiler_tier, git_locks, mirrors, sandbox, scip_full
from server.code.app.index.compiler_tier import SHARED_PACK_KEEP
from server.code.app.index.git_locks import CHECKOUT_LOCK
from server.code.app.index.mirror_locks import try_lock
from server.code.domain.index import tier_health
from server.code.domain.index.repos import checkout_for
from server.code.store import index as code_index
from server.core import leases
from server.settings import settings
from server.workers import pass_context
from tests.unit.claims_fake import HeldLease
from tests.unit.code_fixtures import repo_config
from tests.unit.git_repo import git
from tests.unit.test_code_mirror_git_locks import _killed_fetch

WORKER = "code_scip_ts_delta"
PRODUCER = "typescript"
HELD = "code-x: checkout held (another process runs git in it)"


@dataclass
class _Result:
    repos_checked: int = 0
    deltas_applied: int = 0
    skipped: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)


class _Store:
    """The entry's state rows, and every key a pass read or wrote."""

    def __init__(self) -> None:
        self.state: dict[str, str] = {}
        self.keys: list[str] = []

    async def get_state(self, org: str, ns: str, key: str) -> str:
        self.keys.append(key)
        return self.state.get(key, "")

    async def set_state(self, org: str, ns: str, key: str, value: str, detail: str = "") -> None:
        self.keys.append(key)
        self.state[key] = value

    def record(self) -> tier_health.TierHealth | None:
        key = tier_health.state_key(PRODUCER)
        return tier_health.parse(PRODUCER, self.state.get(key, ""))


@dataclass
class _World:
    root: Path
    bare: Path
    cfg: Any
    checkout: Path
    first: str
    target: str

    @property
    def git_dir(self) -> Path:
        return self.checkout / ".git"


@pytest.fixture
def world(tmp_path: Path) -> _World:
    """A mirror with two commits, and the TypeScript tier's checkout at the first."""
    src = tmp_path / "src"
    src.mkdir()
    git(src, "init", "-q", "-b", "main")
    for name in ("a.ts", "b.ts"):
        (src / name).write_text(f"export const {name[0]} = 1;\n")
        git(src, "add", name)
        git(src, "commit", "-qm", name)
    first, target = git(src, "rev-list", "--reverse", "HEAD").split()
    bare = tmp_path / "repo.git"
    git(tmp_path, "clone", "-q", "--bare", str(src), str(bare))
    cfg = repo_config(
        git_dir=str(bare), git_remote=str(src), scip_checkout_dir=str(tmp_path / "checkout")
    )
    checkout, _, missing = compiler_tier.resolve_checkout(cfg, PRODUCER)
    assert missing is None
    git(checkout, "fetch", "-q", str(bare), first)
    git(checkout, "checkout", "-q", "--force", first)
    return _World(tmp_path, bare, cfg, checkout, first, target)


def _aged(path: Path, *, stale: bool = True) -> Path:
    """`path` made older than the git steps' timeout, or a minute younger."""
    bound = compiler_tier.fetch_timeout_s()
    at = time.time() - (bound + 1 if stale else bound - 60)
    os.utime(path, (at, at))
    return path


def _lock(path: Path, *, stale: bool = True) -> Path:
    """A git lock file at `path`: older than the git steps' timeout, or a minute younger."""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("")
    return _aged(path, stale=stale)


def _keep(path: Path, text: str = "fetch-pack 7 on h\n") -> Path:
    """A pack `.keep` at `path` reading `text`, older than the git steps' timeout: by
    default, what git's fetch writes."""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    return _aged(path)


def _killed_checkout_fetch(world: _World) -> Path:
    """The `.keep` a fetch of the mirror's main into the checkout, killed before it moved
    the ref, left: it and the ref locks it left are older than the git steps' timeout."""
    keep = _killed_fetch(world.git_dir, world.bare, "refs/heads/main")
    for path in [keep, *world.git_dir.rglob("*.lock")]:
        _aged(path)
    return keep


def _store_keep(store: Path, src: Path) -> Path:
    """A submodule store at `store` holding `src`'s objects in a pack kept as a fetch keeps
    it: `index-pack --keep='fetch-pack <pid> on <host>'`."""
    store.mkdir(parents=True)
    git(store, "init", "-q", "--bare")
    pack = subprocess.run(
        ["git", "-C", str(src), "pack-objects", "--stdout", "--revs"],
        input=b"HEAD\n",
        capture_output=True,
        check=True,
    ).stdout
    subprocess.run(
        ["git", "--git-dir", str(store), "index-pack", "--keep=fetch-pack 7 on h", "--stdin"],
        input=pack,
        capture_output=True,
        check=True,
    )
    (keep,) = (store / "objects" / "pack").glob("pack-*.keep")
    return _aged(keep)


async def _ts_steps(repo: Any, cfg: Any, result: _Result) -> None:
    """The TypeScript tier's checkout move: the fetch from the mirror, then the checkout."""
    checkout, bare, missing = await asyncio.to_thread(compiler_tier.resolve_checkout, cfg, PRODUCER)
    if missing:
        result.skipped.append(f"{cfg.namespace}: {missing}")
        return
    target = git(bare, "rev-parse", "main").strip()
    fetch_s = compiler_tier.fetch_timeout_s()
    fetch = compiler_tier.checkout_fetch_args(bare, target)
    await compiler_tier.git(checkout, *fetch, local_remote=bare, timeout_s=fetch_s)
    await compiler_tier.git(checkout, "checkout", "--force", target, timeout_s=fetch_s)
    result.deltas_applied += 1


async def _pass(cfg: Any, store: _Store, run_repo: Any = _ts_steps, **options: Any) -> _Result:
    pass_context.begin(WORKER)
    try:
        with (
            patch("server.code.store.index.CodeRepo", return_value=store),
            patch("server.code.domain.index.repos.configured_repos", return_value=[cfg]),
            patch.object(compiler_tier, "worker_owns", AsyncMock(return_value=True)),
        ):
            return await compiler_tier.run_tier(
                WORKER, PRODUCER, "scip_commit_ts", _Result(), run_repo, **options
            )
    finally:
        pass_context.clear()


def _head(world: _World) -> str:
    return git(world.checkout, "rev-parse", "HEAD").strip()


def _removals(caplog: pytest.LogCaptureFixture) -> list[str]:
    return [r.getMessage() for r in caplog.records if "removed git lock" in r.getMessage()]


class _Leases:
    """`leases.take` answering a `HeldLease` each time, the last one kept."""

    def __init__(self) -> None:
        self.taken: list[HeldLease] = []

    async def take(self, name: str, **_: Any) -> HeldLease:
        self.taken.append(HeldLease(name))
        return self.taken[-1]


def _mode(monkeypatch: pytest.MonkeyPatch, *, postgres: bool) -> _Leases:
    monkeypatch.setattr(compiler_tier, "pg", SimpleNamespace(enabled=lambda: postgres))
    taken = _Leases()
    monkeypatch.setattr(leases, "take", taken.take)
    return taken


def _held_by_another(checkout: Path) -> int:
    """`checkout`'s lock held by what the test stands for: another process."""
    fd = os.open(checkout / ".git" / CHECKOUT_LOCK, os.O_RDWR | os.O_CREAT, 0o600)
    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    return fd


# ---------------------------------------------------------------------------
# The judge: a stale lock goes, a young one stays
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("postgres", [False, True])
async def test_a_lock_a_stopped_pass_left_is_removed_and_the_pass_succeeds(
    world: _World, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch, postgres: bool
) -> None:
    """The incident: a killed `git checkout` left `.git/index.lock`, and every later pass
    failed with 'File exists'. ClickHouse-only takes no lease, only the checkout lock; in
    Postgres mode the checkout lock is taken inside the entry's lease. Neither the judge
    nor the checkout lock reads or writes the store."""
    taken = _mode(monkeypatch, postgres=postgres)
    index_lock = _lock(world.git_dir / "index.lock")
    store = _Store()
    caplog.set_level(logging.WARNING, logger="loom.code_index.git_locks")
    result = await _pass(world.cfg, store)
    assert not result.errors and result.deltas_applied == 1
    assert not index_lock.exists() and _head(world) == world.target
    record = store.record()
    assert record is not None and record.state == "ok"
    (message,) = _removals(caplog)
    bound = compiler_tier.fetch_timeout_s()
    assert str(index_lock) in message and f"past the {bound:.0f} s bound" in message
    age = re.search(r"\((\d+) s old", message)
    assert age is not None and bound + 1 <= int(age.group(1)) < bound + 60
    assert set(store.keys) == {tier_health.state_key(PRODUCER)}
    assert [t.name for t in taken.taken] == (["code_tier:typescript:o/code-x"] if postgres else [])


@pytest.mark.asyncio
@pytest.mark.parametrize("postgres", [False, True])
async def test_a_pack_keep_a_stopped_fetch_left_is_removed_by_the_pass(
    world: _World, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch, postgres: bool
) -> None:
    """A fetch into the checkout or a submodule store killed before it moved the refs left
    its pack kept by git's `fetch-pack <pid> on <host>` `.keep`, which no gc rewrites. The
    pass removes both `.keep`s under the checkout lock and keeps the packs and Loom's own
    shared-pack `.keep`; the judge reads and writes no store."""
    taken = _mode(monkeypatch, postgres=postgres)
    keep = _killed_checkout_fetch(world)
    store_keep = _store_keep(world.git_dir / "modules" / "sub", world.root / "src")
    shared = _keep(world.git_dir / "objects" / "pack" / "pack-shared.keep", SHARED_PACK_KEEP)
    store = _Store()
    caplog.set_level(logging.WARNING, logger="loom.code_index.git_locks")
    result = await _pass(world.cfg, store)
    assert not result.errors and result.deltas_applied == 1 and _head(world) == world.target
    assert not keep.exists() and not store_keep.exists() and shared.exists()
    assert keep.with_suffix(".pack").exists() and store_keep.with_suffix(".pack").exists()
    record = store.record()
    assert record is not None and record.state == "ok"
    removals = [m for m in caplog.messages if "removed pack keep" in m]
    assert len(removals) == 2
    assert any(f"{WORKER}: removed pack keep {keep} of fetch-pack " in m for m in removals)
    assert any(f"removed pack keep {store_keep} of fetch-pack 7 on h (" in m for m in removals)
    assert set(store.keys) == {tier_health.state_key(PRODUCER)}
    assert [t.name for t in taken.taken] == (["code_tier:typescript:o/code-x"] if postgres else [])


@pytest.mark.asyncio
async def test_a_lock_younger_than_the_git_steps_timeout_stays_and_the_pass_fails(
    world: _World,
) -> None:
    index_lock = _lock(world.git_dir / "index.lock", stale=False)
    store = _Store()
    result = await _pass(world.cfg, store)
    assert index_lock.exists() and _head(world) == world.first
    assert len(result.errors) == 1
    record = store.record()
    assert record is not None and record.failing and record.kind == "git_lock"
    assert "index.lock" in record.error


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("make", "name"), [(_lock, "index.lock"), (_keep, "objects/pack/pack-a.keep")]
)
async def test_a_pass_that_lost_its_lease_removes_nothing(
    world: _World, monkeypatch: pytest.MonkeyPatch, make: Callable[[Path], Path], name: str
) -> None:
    """A pass that lost its lease removes neither a stale lock nor a stopped fetch's
    `.keep`. Each case holds only its one stale file, so the `.keep` case reaches the
    `check_held()` before the `.keep`'s own removal, not the one before index.lock's."""
    taken = _mode(monkeypatch, postgres=True)
    left = make(world.git_dir / name)

    async def lost_first(repo: Any, cfg: Any, result: _Result) -> None:
        taken.taken[-1].lost = True
        await _ts_steps(repo, cfg, result)

    store = _Store()
    result = await _pass(world.cfg, store, lost_first)
    assert left.exists() and _head(world) == world.first
    assert len(result.errors) == 1 and "EntryLockLost" in result.errors[0]
    assert store.record() is None


# ---------------------------------------------------------------------------
# A live git keeps the checkout: an orphaned job, another pass of this process
# ---------------------------------------------------------------------------


def _orphan(world: _World) -> subprocess.Popen[bytes]:
    """A git job that holds the checkout's lock after its worker closed its copy, as one
    a killed worker left behind would: `git cat-file --batch`, waiting on its stdin."""
    fd = os.open(world.git_dir / CHECKOUT_LOCK, os.O_RDWR | os.O_CREAT, 0o600)
    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    try:
        return subprocess.Popen(
            ["git", "-C", str(world.checkout), "cat-file", "--batch"],
            stdin=subprocess.PIPE,
            stdout=subprocess.DEVNULL,
            pass_fds=(fd,),
        )
    finally:
        os.close(fd)


@pytest.mark.asyncio
async def test_a_git_job_that_outlived_its_worker_keeps_the_checkout_until_it_exits(
    world: _World,
) -> None:
    index_lock = _lock(world.git_dir / "index.lock")
    orphan = _orphan(world)
    try:
        store = _Store()
        result = await _pass(world.cfg, store)
        assert result.skipped == [HELD] and not result.errors and result.deltas_applied == 0
        assert index_lock.exists() and _head(world) == world.first
        assert store.record() is None
    finally:
        orphan.kill()
        orphan.wait()
        assert orphan.stdin is not None
        orphan.stdin.close()
    store = _Store()
    result = await _pass(world.cfg, store)
    assert not result.errors and not index_lock.exists() and _head(world) == world.target


@pytest.mark.asyncio
async def test_a_second_pass_of_this_process_skips_the_checkout_the_first_holds(
    world: _World,
) -> None:
    """The first pass holds the checkout from the moment it accepted it; a stale lock
    that shows up while it waits is its own to judge at its next step, not the second
    pass's."""
    fetched, release = asyncio.Event(), asyncio.Event()

    async def blocked_after_fetch(repo: Any, cfg: Any, result: _Result) -> None:
        checkout = Path(compiler_tier.resolve_checkout(cfg, PRODUCER)[0])
        fetch = compiler_tier.checkout_fetch_args(world.bare, world.target)
        await compiler_tier.git(checkout, *fetch, local_remote=world.bare, timeout_s=60)
        fetched.set()
        await release.wait()
        await compiler_tier.git(checkout, "checkout", "--force", world.target, timeout_s=60)
        result.deltas_applied += 1

    first = asyncio.create_task(_pass(world.cfg, _Store(), blocked_after_fetch))
    await fetched.wait()
    index_lock = _lock(world.git_dir / "index.lock")
    second = await _pass(world.cfg, _Store())
    assert second.skipped == [HELD] and second.deltas_applied == 0
    assert index_lock.exists() and _head(world) == world.first
    release.set()
    done = await first
    assert not done.errors and not index_lock.exists() and _head(world) == world.target


@pytest.mark.asyncio
async def test_a_pass_cut_while_its_thread_resolves_the_checkout_leaves_the_checkout_free(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A pass cut at its deadline while its thread still resolves the checkout: the thread
    takes the lock after the pass ended, lets it go and stops there, so it shares no packs
    without the lock and the next pass of this process gets the checkout."""
    inside, go, done = threading.Event(), threading.Event(), threading.Event()
    stopped: list[git_locks.CheckoutHeld] = []
    shared: list[Path] = []
    check = compiler_tier._checkout_metadata_error

    def held_up(checkout: Path) -> str | None:
        inside.set()
        go.wait(30)
        return check(checkout)

    def resolve(cfg: Any) -> None:
        try:
            compiler_tier.resolve_checkout(cfg, PRODUCER)
        except git_locks.CheckoutHeld as e:
            stopped.append(e)
        finally:
            done.set()

    async def resolving(repo: Any, cfg: Any, result: _Result) -> None:
        await asyncio.to_thread(resolve, cfg)

    monkeypatch.setattr(compiler_tier, "_checkout_metadata_error", held_up)
    monkeypatch.setattr(settings, "code_compiler_share_mirror_packs", True)
    monkeypatch.setattr(compiler_tier, "_share_mirror_packs", lambda tree, _b: shared.append(tree))
    task = asyncio.create_task(_pass(world.cfg, _Store(), resolving))
    assert await asyncio.to_thread(inside.wait, 30)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    go.set()
    assert await asyncio.to_thread(done.wait, 30)
    assert _free(world.git_dir / CHECKOUT_LOCK)
    assert len(stopped) == 1 and shared == []
    async with git_locks.holding(world.checkout, WORKER, at_once=True):
        pass


@pytest.mark.asyncio
async def test_each_git_step_of_a_pass_hands_its_job_the_checkout_lock(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The pass's own git jobs inherit the checkout lock, so one that outlives a killed
    worker keeps the checkout; outside a pass a git step hands none."""
    steps: list[tuple[str, list[int]]] = []
    run_job = compiler_tier.run_job

    async def observed(argv: list[str], **job: Any) -> Any:
        held = [os.fstat(fd).st_ino for fd in job.get("hold_fds", ())]
        steps.append((argv[argv.index("maintenance.auto=false") + 1], held))
        return await run_job(argv, **job)

    monkeypatch.setattr(compiler_tier, "run_job", observed)
    result = await _pass(world.cfg, _Store())
    assert not result.errors and result.deltas_applied == 1
    lock = os.stat(world.git_dir / CHECKOUT_LOCK).st_ino
    assert steps == [("fetch", [lock]), ("checkout", [lock])]

    steps.clear()
    await compiler_tier.git(world.checkout, "checkout", "--force", world.first, timeout_s=60)
    assert steps == [("checkout", [])]


@pytest.mark.asyncio
async def test_a_plain_job_that_holds_a_lock_ends_itself_past_its_timeout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A worker killed mid-job leaves a git job that nobody waits on or kills: it ends
    itself a grace past its own timeout, so the lock it inherited is not kept for as
    long as a stalled network read hangs."""
    if sandbox._timeout() is None:
        pytest.skip("coreutils timeout not installed")
    monkeypatch.setattr(sandbox, "_HELD_JOB_GRACE_S", 1)
    started: list[Any] = []

    async def worker_gone(proc: Any, job: Any, secrets: Any) -> sandbox.JobResult:
        started.append(proc)
        return sandbox.JobResult(0, b"", b"")

    monkeypatch.setattr(sandbox, "_result", worker_gone)
    lock = tmp_path / "lock"
    fd = os.open(lock, os.O_RDWR | os.O_CREAT, 0o600)
    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    try:
        await sandbox.run_job(
            ["sleep", "30"], env={"PATH": "/usr/bin:/bin"}, timeout_s=1, hold_fds=[fd]
        )
    finally:
        os.close(fd)
    (proc,) = started
    try:
        assert try_lock(str(lock)) is None, "the job holds the lock its caller let go"
        await asyncio.wait_for(proc.wait(), timeout=15)
    finally:
        with contextlib.suppress(ProcessLookupError):
            os.killpg(proc.pid, signal.SIGKILL)
    again = try_lock(str(lock))
    assert again is not None
    os.close(again)


@pytest.mark.asyncio
async def test_a_plain_job_holds_the_descriptors_it_is_given_until_its_group_is_killed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    lock, started = tmp_path / "lock", asyncio.Event()
    spawn = sandbox.asyncio.create_subprocess_exec

    async def spawned(*argv: Any, **kw: Any) -> Any:
        proc = await spawn(*argv, **kw)
        started.set()
        return proc

    monkeypatch.setattr(sandbox.asyncio, "create_subprocess_exec", spawned)
    fd = os.open(lock, os.O_RDWR | os.O_CREAT, 0o600)
    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    job = asyncio.create_task(
        sandbox.run_job(["sleep", "30"], env={"PATH": "/usr/bin:/bin"}, timeout_s=60, hold_fds=[fd])
    )
    try:
        await started.wait()
    finally:
        os.close(fd)
    assert try_lock(str(lock)) is None, "the job holds the lock its caller let go"
    job.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await job
    again = try_lock(str(lock))
    assert again is not None
    os.close(again)


@pytest.mark.asyncio
@pytest.mark.skipif(sys.platform != "linux", reason="bwrap and its seccomp descriptor are Linux's")
async def test_a_bwrap_job_gets_no_held_descriptor_and_a_seatbelt_job_does(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A bwrap job ends with its worker (--die-with-parent, its own pid namespace), so it
    needs none; a Seatbelt job can outlive it, as a plain one can, so it also ends itself
    past its timeout."""
    seen: list[tuple[int, ...]] = []
    argvs: list[tuple[str, ...]] = []

    async def capture(*argv: str, **kw: Any) -> Any:
        seen.append(tuple(kw["pass_fds"]))
        argvs.append(argv)
        raise OSError("not started")

    monkeypatch.setattr(sandbox.asyncio, "create_subprocess_exec", capture)
    held = os.open(tmp_path / "lock", os.O_RDWR | os.O_CREAT, 0o600)
    listener = sandbox._relay_listener()
    relay = listener.fileno()
    try:
        job: Any = {"env": {}, "timeout_s": 5.0, "hold_fds": [held]}
        with pytest.raises(OSError, match="not started"):
            await sandbox._start_bwrap(["true"], job, {}, str(tmp_path), [], "")
        with pytest.raises(OSError, match="not started"):
            await sandbox._start_seatbelt(["true"], job, {}, str(tmp_path), [], listener, None)
    finally:
        listener.close()
        os.close(held)
    (bwrap,), seatbelt = seen[0], seen[1]
    assert bwrap != held, "bwrap gets its seccomp descriptor alone"
    assert seatbelt == (relay, held)
    timeout = sandbox._timeout()
    assert timeout not in argvs[0]
    if timeout is not None:
        assert argvs[1][:4] == (timeout, "-k", "30", "35")


# ---------------------------------------------------------------------------
# Nothing outside the checkout's .git, and nothing through a link
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_only_the_checkouts_own_git_locks_go(world: _World, tmp_path: Path) -> None:
    outside = tmp_path / "outside"
    store_link = tmp_path / "outside-store"
    (store_link / "objects").mkdir(parents=True)
    (store_link / "HEAD").write_text("ref: refs/heads/main\n")
    (world.git_dir / "modules").mkdir()
    os.symlink(store_link, world.git_dir / "modules" / "linked")
    os.symlink(outside, world.git_dir / "refs" / "heads" / "out")
    graphs = tmp_path / "outside-graphs"
    (world.git_dir / "objects" / "info").mkdir(parents=True, exist_ok=True)
    os.symlink(graphs, world.git_dir / "objects" / "info" / "commit-graphs")
    reflogs = tmp_path / "outside-logs"
    os.symlink(reflogs, world.git_dir / "logs" / "refs")
    sub = world.git_dir / "modules" / "sub"
    (sub / "objects").mkdir(parents=True)
    (sub / "HEAD").write_text("ref: refs/heads/main\n")
    kept = [
        _lock(tmp_path / "index.lock"),  # the checkout's parent
        _lock(tmp_path / "checkout.go" / ".git" / "index.lock"),  # a sibling tier's
        _lock(world.bare / "packed-refs.lock"),  # the mirror
        _lock(world.bare / "shallow.lock"),
        _lock(outside / "x.lock"),  # through .git/refs/heads/out
        _lock(store_link / "index.lock"),  # through .git/modules/linked
        _lock(graphs / "commit-graph-chain.lock"),  # through .git/objects/info/commit-graphs
        _lock(reflogs / "heads" / "main.lock"),  # through .git/logs/refs
        _lock(world.checkout / "a.lock"),  # the work tree
    ]
    removed = [
        _lock(world.git_dir / "index.lock"),
        _lock(world.git_dir / "refs" / "loom" / "scip-head.lock"),
        _lock(world.git_dir / "config.lock"),
        _lock(sub / "index.lock"),
        _lock(sub / "refs" / "heads" / "main.lock"),
        _lock(world.git_dir / "objects" / "info" / "commit-graph.lock"),
        _lock(sub / "objects" / "info" / "commit-graphs" / "commit-graph-chain.lock"),
        _lock(world.git_dir / "gc.pid.lock"),
        _lock(world.git_dir / "logs" / "HEAD.lock"),
        _lock(sub / "logs" / "refs" / "heads" / "main.lock"),
    ]
    await _pass(world.cfg, _Store())
    assert [p for p in kept if not p.exists()] == []
    assert [p for p in removed if p.exists()] == []


@pytest.mark.asyncio
async def test_a_checkout_whose_git_directory_is_a_link_loses_nothing(
    world: _World, tmp_path: Path
) -> None:
    real = tmp_path / "real.git"
    world.git_dir.rename(real)
    os.symlink(real, world.git_dir)
    index_lock = _lock(real / "index.lock")
    result = await _pass(world.cfg, _Store())
    assert index_lock.exists() and not (real / CHECKOUT_LOCK).exists()
    assert result.skipped and "standalone .git directory" in result.skipped[0]


# ---------------------------------------------------------------------------
# The checkout gc
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_the_checkout_gc_removes_a_stale_lock_first_and_holds_the_checkout(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The stale lock and a stopped fetch's `.keep` go before the gc, which merges the pack
    that `.keep` kept; outside a pass both stay."""
    monkeypatch.setattr(settings, "code_mirror_gc_interval_h", 1)
    monkeypatch.setattr(settings, "code_mirror_gc_margin_gb", 0)
    runs: list[tuple[str, bool, bool, int]] = []
    real_gc = mirrors._low_priority_git

    async def low_priority_git(git_dir: str, *args: str, hold: Any = ()) -> int:
        lock = os.stat(world.git_dir / CHECKOUT_LOCK).st_ino
        holds_it = [os.fstat(fd).st_ino for fd in hold] == [lock]
        left = (world.git_dir / "packed-refs.lock").exists()
        keeps = len(list((world.git_dir / "objects" / "pack").glob("*.keep")))
        runs.append((args[-3], holds_it, left, keeps))
        return await real_gc(git_dir, *args, hold=hold)

    monkeypatch.setattr(mirrors, "_low_priority_git", low_priority_git)
    keep = _killed_checkout_fetch(world)
    _lock(world.git_dir / "packed-refs.lock")
    async with git_locks.holding(world.checkout, WORKER):
        await compiler_tier.gc_tier_checkout(world.cfg, PRODUCER)
    assert runs == [("gc", True, False, 0)]
    assert not keep.with_suffix(".pack").exists()  # merged

    runs.clear()
    packed = _lock(world.git_dir / "packed-refs.lock")
    keep = _keep(world.git_dir / "objects" / "pack" / "pack-a.keep")
    (world.git_dir / "loom-gc-at").unlink()
    await compiler_tier.gc_tier_checkout(world.cfg, PRODUCER)  # outside a pass
    assert runs == [("gc", False, True, 1)] and packed.exists() and keep.exists()


@pytest.mark.asyncio
@pytest.mark.parametrize("postgres", [False, True])
async def test_a_checkout_gc_that_finds_the_checkout_held_skips_quietly(
    world: _World, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch, postgres: bool
) -> None:
    """An entry already current takes no checkout lock, so the gc after it is the first to
    try it, and another process holds it: the gc is skipped with a DEBUG line, not logged as
    a failure, and its mark stays for a later pass that finds the checkout free."""
    taken = _mode(monkeypatch, postgres=postgres)
    monkeypatch.setattr(settings, "code_mirror_gc_interval_h", 1)
    monkeypatch.setattr(settings, "code_mirror_gc_margin_gb", 0)
    mark = world.git_dir / mirrors._GC_MARK
    mark.write_text("")
    at = time.time() - 7200  # the gc is due
    os.utime(mark, (at, at))
    before = mark.stat().st_mtime_ns
    gc = AsyncMock(return_value=0)
    monkeypatch.setattr(mirrors, "_low_priority_git", gc)

    async def current(repo: Any, cfg: Any, result: _Result) -> bool:
        return False

    store = _Store()
    caplog.set_level(logging.DEBUG)
    fd = _held_by_another(world.checkout)
    try:
        result = await _pass(world.cfg, store, current, gc_checkout=True)
    finally:
        os.close(fd)
    assert not result.errors and not result.skipped
    loggers = {"loom.code_index.compiler_tier", "loom.code_index.git_locks"}
    loud = [r for r in caplog.records if r.name in loggers and r.levelno >= logging.WARNING]
    assert [r.getMessage() for r in loud] == []
    (skip,) = [r for r in caplog.records if "checkout gc" in r.getMessage()]
    assert skip.levelno == logging.DEBUG and str(world.git_dir) in skip.getMessage()
    gc.assert_not_awaited()
    assert mark.stat().st_mtime_ns == before
    record = store.record()
    assert record is not None and record.state == "ok"
    assert [t.name for t in taken.taken] == (["code_tier:typescript:o/code-x"] if postgres else [])


async def _until(check: Callable[[], bool]) -> None:
    while not check():  # noqa: ASYNC110 — other processes change it
        await asyncio.sleep(0.05)


def _free(lock: Path) -> bool:
    fd = try_lock(str(lock))
    if fd is not None:
        os.close(fd)
    return fd is not None


@pytest.mark.asyncio
@pytest.mark.parametrize("end", ["timeout", "cancel"])
async def test_a_checkout_gc_ended_early_ends_the_repack_it_started(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, end: str
) -> None:
    """`git gc` forks the repack that writes the packs, and the repack inherits the
    checkout's lock: a gc ended at its timeout or by a cancelled pass takes the repack
    with it, so the checkout is free once the pass lets go of the lock."""
    bin_dir, started, lock = tmp_path / "bin", tmp_path / "repack-started", tmp_path / "lock"
    bin_dir.mkdir()
    fake_gc = bin_dir / "git"
    fake_gc.write_text("#!/bin/sh\nsh -c 'touch \"$STARTED\"; exec sleep 30' &\nwait\n")
    fake_gc.chmod(0o755)
    env = {"PATH": f"{bin_dir}:/usr/bin:/bin", "STARTED": str(started)}
    monkeypatch.setattr(mirrors.gitrepo, "auth_env", lambda: env)
    monkeypatch.setattr(settings, "code_mirror_gc_timeout_s", 3 if end == "timeout" else 60)
    fd = os.open(lock, os.O_RDWR | os.O_CREAT, 0o600)
    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    try:
        gc = asyncio.create_task(mirrors._low_priority_git(str(tmp_path), "gc", hold=(fd,)))
        await asyncio.wait_for(_until(started.exists), timeout=10)
        if end == "timeout":
            assert await gc == -1
        else:
            gc.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await gc
    finally:
        os.close(fd)
    await asyncio.wait_for(_until(lambda: _free(lock)), timeout=5)


@pytest.mark.asyncio
async def test_the_partial_pack_a_killed_gc_left_goes_at_the_next_gc(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A gc killed mid-write leaves the pack files its repack had not finished, and the gc
    runs without the prune that would delete them. The next `gc_if_due` deletes those
    older than the longest a gc or fetch runs, and keeps a younger one a live fetch of
    the mirror may be writing."""
    git_dir, bin_dir = tmp_path / "r.git", tmp_path / "bin"
    git(tmp_path, "init", "-q", "--bare", str(git_dir))
    packs = git_dir / "objects" / "pack"
    bin_dir.mkdir()
    fake_gc = bin_dir / "git"  # its pack-objects writes, and is killed before it renames
    fake_gc.write_text(
        '#!/bin/sh\nsh -c \'echo x > "$PACKS/tmp_pack_a"; echo x > "$PACKS/.tmp-1-pack-a.pack";'
        " exec sleep 30' &\nwait\n"
    )
    fake_gc.chmod(0o755)
    real_env = mirrors.gitrepo.auth_env
    env = {"PATH": f"{bin_dir}:/usr/bin:/bin", "PACKS": str(packs)}
    monkeypatch.setattr(mirrors.gitrepo, "auth_env", lambda: env)
    monkeypatch.setattr(settings, "code_mirror_gc_timeout_s", 60)
    monkeypatch.setattr(settings, "code_git_fetch_timeout_s", 600)
    gc = asyncio.create_task(mirrors._low_priority_git(str(git_dir), "gc"))
    left = [packs / "tmp_pack_a", packs / ".tmp-1-pack-a.pack"]
    await asyncio.wait_for(_until(lambda: all(p.exists() for p in left)), timeout=10)
    gc.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await gc
    assert all(p.exists() for p in left)  # what the kill leaves

    at = time.time() - 601
    for path in left:
        os.utime(path, (at, at))
    live = packs / "tmp_pack_b"
    live.write_text("x")
    at = time.time() - 120  # past the gc's timeout, not the fetch's
    os.utime(live, (at, at))
    monkeypatch.setattr(mirrors.gitrepo, "auth_env", real_env)
    monkeypatch.setattr(settings, "code_mirror_gc_margin_gb", 0.0)
    monkeypatch.setattr(settings, "code_mirror_gc_interval_h", 168.0)
    await mirrors.gc_if_due(str(git_dir))
    assert (git_dir / mirrors._GC_MARK).exists()  # the gc was due
    assert sorted(p.name for p in packs.iterdir() if "tmp" in p.name) == ["tmp_pack_b"]


@pytest.mark.asyncio
async def test_the_partial_pack_a_killed_fetch_left_goes_with_the_gc_off(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With the gc interval at 0 no gc runs, but a killed fetch's partial pack still goes
    at the next round."""
    git_dir = tmp_path / "r.git"
    git(tmp_path, "init", "-q", "--bare", str(git_dir))
    left = git_dir / "objects" / "pack" / "tmp_pack_a"
    left.write_text("x")
    at = time.time() - 601
    os.utime(left, (at, at))
    monkeypatch.setattr(settings, "code_mirror_gc_timeout_s", 60)
    monkeypatch.setattr(settings, "code_git_fetch_timeout_s", 600)
    monkeypatch.setattr(settings, "code_mirror_gc_interval_h", 0.0)
    await mirrors.gc_if_due(str(git_dir))
    assert not left.exists()
    assert not (git_dir / mirrors._GC_MARK).exists()  # no gc was due


@pytest.mark.asyncio
async def test_a_reflog_lock_a_killed_gc_left_goes_and_the_next_gc_runs(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A checkout's gc expires its reflogs first: one killed there left logs/HEAD.lock,
    and every later gc exited 128 ('failed to run reflog'). In a pass the stale lock goes
    first, and the gc runs."""
    monkeypatch.setattr(settings, "code_mirror_gc_interval_h", 1)
    monkeypatch.setattr(settings, "code_mirror_gc_margin_gb", 0)
    low_priority_git = mirrors._low_priority_git
    codes: list[int] = []

    async def gc(git_dir: str, *args: str, hold: Any = ()) -> int:
        codes.append(await low_priority_git(git_dir, *args, hold=hold))
        return codes[-1]

    monkeypatch.setattr(mirrors, "_low_priority_git", gc)
    lock = _lock(world.git_dir / "logs" / "HEAD.lock")
    async with git_locks.holding(world.checkout, WORKER):
        await compiler_tier.gc_tier_checkout(world.cfg, PRODUCER)
    assert codes == [0] and not lock.exists()


# ---------------------------------------------------------------------------
# `loom code scip-full`: the checkout is held before it is resolved
# ---------------------------------------------------------------------------


def _clang_checkout(world: _World) -> Path:
    """The C/C++ tier's checkout of the entry, with its own pack of the first commit and a
    gc mark, beside a mirror repacked into one pack the checkout lacks."""
    checkout, _, missing = compiler_tier.resolve_checkout(world.cfg, scip_full.PRODUCER)
    assert missing is None
    git(checkout, "fetch", "-q", str(world.bare), world.first)
    git(checkout, "repack", "-adq")
    (checkout / ".git" / mirrors._GC_MARK).write_text("")
    git(world.bare, "repack", "-adq")
    return checkout


def _scip_full(monkeypatch: pytest.MonkeyPatch, world: _World) -> AsyncMock:
    """`loom code scip-full` of the entry with the mirror's packs shared, scip-clang a file,
    no sandbox needed and the index itself a stub, which it returns."""
    monkeypatch.setattr(settings, "code_compiler_share_mirror_packs", True)
    clang = world.root / "scip-clang"
    clang.write_text("")
    monkeypatch.setattr(settings, "code_scip_clang_path", str(clang))
    monkeypatch.setattr(compiler_tier, "unsandboxed_skip", lambda *_a, **_k: "")
    store = _Store()
    store.state["git_head"] = world.target
    monkeypatch.setattr(code_index, "CodeRepo", lambda: store)
    full_index = AsyncMock(return_value=(SimpleNamespace(model_dump=dict), ""))
    monkeypatch.setattr(scip_full, "full_index", full_index)
    return full_index


async def _run_scip_full(world: _World) -> int:
    args = argparse.Namespace(checkout="", jobs=0, apply_delta="", keep_delta="")
    return await code_scip._scip_full_locked(args, "o", "code-x", world.cfg)


@pytest.mark.asyncio
async def test_scip_full_touches_no_checkout_another_process_holds(
    world: _World, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Resolving the checkout links the mirror's new pack with its `.keep` and drops the gc
    mark. With the checkout held by another process the command stops before that, and
    writes nothing there."""
    full_index = _scip_full(monkeypatch, world)
    checkout = _clang_checkout(world)
    packs = checkout / ".git" / "objects" / "pack"
    before = sorted(os.listdir(packs))
    fd = _held_by_another(checkout)
    try:
        assert await _run_scip_full(world) == 1
    finally:
        os.close(fd)
    assert "checkout held" in capsys.readouterr().err
    assert sorted(os.listdir(packs)) == before
    assert (checkout / ".git" / mirrors._GC_MARK).exists()
    full_index.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("held", [False, True])
async def test_scip_full_skips_an_entry_the_sandbox_rule_refuses_before_its_checkout(
    world: _World, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], held: bool
) -> None:
    """A refused entry is a skip before its checkout is held or resolved, as in the pass: a
    missing checkout is not made, and one another process holds is still the entry's skip
    (exit 0), not 'checkout held'."""
    full_index = _scip_full(monkeypatch, world)
    refused = compiler_tier.UNSANDBOXED_SKIP
    monkeypatch.setattr(compiler_tier, "unsandboxed_skip", lambda *_a, **_k: refused)
    checkout = Path(checkout_for(world.cfg, scip_full.PRODUCER))
    fd = _held_by_another(_clang_checkout(world)) if held else None
    try:
        assert await _run_scip_full(world) == 0
    finally:
        if fd is not None:
            os.close(fd)
    err = capsys.readouterr().err
    assert refused in err and "checkout held" not in err
    assert await asyncio.to_thread(checkout.exists) == held
    full_index.assert_not_awaited()


@pytest.mark.asyncio
async def test_scip_full_shares_the_mirrors_packs_while_it_holds_the_checkout(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The mirror's packs are shared into the checkout under the command's own checkout
    lock, which is free again once the command ends."""
    full_index = _scip_full(monkeypatch, world)
    checkout = _clang_checkout(world)
    share = compiler_tier._share_mirror_packs
    held: list[bool] = []

    def observed(tree: Path, bare: Path) -> None:
        held.append(not _free(tree / ".git" / CHECKOUT_LOCK))
        share(tree, bare)

    monkeypatch.setattr(compiler_tier, "_share_mirror_packs", observed)
    assert await _run_scip_full(world) == 0
    assert held == [True]
    assert full_index.await_args is not None
    assert full_index.await_args.args[2] == checkout.resolve()
    assert _free(checkout / ".git" / CHECKOUT_LOCK)

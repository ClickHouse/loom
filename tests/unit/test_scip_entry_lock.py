"""Per-entry compiler-tier locks: a full pass and a delta never work on one
entry at once, other entries go on, and shell and Python lock the same file."""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import fcntl
import os
import shutil
import stat
import subprocess
import sys
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, Mock, patch

import pytest

from server.code.app.index import compiler_tier
from server.code.app.index.entry_lock import EntryLockHeld, entry_lock, entry_lock_path
from tests.unit.claims_fake import FakeLockTable, HeldLease, held_leases
from tests.unit.code_fixtures import repo_config


@pytest.fixture(autouse=True)
def _lock_dir(monkeypatch, tmp_path, request):
    from server.settings import settings

    monkeypatch.setattr(settings, "code_scip_lock_dir", str(tmp_path / "locks"))

    async def _connected(*_a: Any) -> None:
        return None  # `entry-lock` connects for its org; the lock is what is tested here

    monkeypatch.setattr("server.cli.code_scip.connect_code_plane", _connected)
    if not {"keeper", "no_clickhouse"} & set(request.fixturenames):
        # The deployment-wide lease is tested below against a fake lock table.
        held_leases(monkeypatch)


def _Cfg(namespace: str) -> Any:
    return repo_config(org="acme", namespace=namespace, scip_producer="clang")


def _hold(path: Path) -> int:
    """Take the lock through a separate open file, as another process would."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_RDWR | os.O_CREAT)
    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    return fd


def test_lock_path_is_one_file_per_entry(tmp_path) -> None:
    p = entry_lock_path("acme", "code-web")
    assert p == tmp_path / "locks" / "scip.acme.code-web.lock"
    # Dots and slashes are encoded, so no two entries share a file.
    assert entry_lock_path("a.b", "c") != entry_lock_path("a", "b.c")
    assert "/" not in entry_lock_path("acme", "x/y").name


@pytest.mark.asyncio
async def test_new_entry_lock_does_not_grant_access_to_other_users() -> None:
    async with entry_lock("acme", "code-web", wait=False) as path:
        assert stat.S_IMODE(path.stat().st_mode) == 0o600


@pytest.mark.asyncio
async def test_non_blocking_raises_when_held_and_releases_on_exit() -> None:
    fd = _hold(entry_lock_path("acme", "code-web"))
    try:
        with pytest.raises(EntryLockHeld):
            async with entry_lock("acme", "code-web", wait=False):
                pass
        # A different entry is free.
        async with entry_lock("acme", "code-api", wait=False):
            pass
    finally:
        os.close(fd)
    async with entry_lock("acme", "code-web", wait=False) as path:
        assert path.exists()
    async with entry_lock("acme", "code-web", wait=False):
        pass  # released by the previous block


@pytest.mark.asyncio
async def test_run_pass_skips_the_held_entry_and_runs_the_others() -> None:
    from server.code.workers import scip_delta as w

    fd = _hold(entry_lock_path("acme", "code-busy"))
    run_repo = AsyncMock()
    try:
        with (
            patch("server.code.store.index.CodeRepo", return_value=AsyncMock()),
            patch(
                "server.code.domain.index.repos.configured_repos",
                return_value=[_Cfg("code-busy"), _Cfg("code-free")],
            ),
            patch.object(compiler_tier, "worker_owns", AsyncMock(return_value=True)),
            patch.object(w, "_run_repo", run_repo),
        ):
            res = await w.run_pass()
    finally:
        os.close(fd)
    assert res.repos_checked == 2
    assert res.skipped == ["code-busy: entry lock held (full pass running)"]
    assert [c.args[1].namespace for c in run_repo.await_args_list] == ["code-free"]
    assert not res.errors


@pytest.mark.asyncio
async def test_run_pass_holds_the_entry_lock_while_it_works() -> None:
    from server.code.workers import scip_delta as w

    seen: list[bool] = []

    async def run_repo(repo, cfg, result):
        try:
            async with entry_lock(cfg.org, cfg.namespace, wait=False):
                seen.append(False)
        except EntryLockHeld:
            seen.append(True)

    with (
        patch("server.code.store.index.CodeRepo", return_value=AsyncMock()),
        patch(
            "server.code.domain.index.repos.configured_repos",
            return_value=[_Cfg("code-web")],
        ),
        patch.object(compiler_tier, "worker_owns", AsyncMock(return_value=True)),
        patch.object(w, "_run_repo", run_repo),
    ):
        await w.run_pass()
    assert seen == [True]


@pytest.mark.asyncio
async def test_scip_full_waits_for_a_delta_on_its_entry() -> None:
    from server.cli import code_scip

    fd = _hold(entry_lock_path("acme", "code-web"))
    locked = AsyncMock(return_value=0)
    args = argparse.Namespace(org="acme", namespace="code-web")
    with (
        patch("server.core.ch.get_client", return_value=AsyncMock()),
        patch.object(code_scip, "_repo_cfg", return_value=_Cfg("code-web")),
        patch.object(code_scip, "_scip_full_locked", locked),
    ):
        task = asyncio.create_task(code_scip._scip_full(args))
        await asyncio.sleep(0.3)
        assert not locked.await_count, "the full pass ran while a delta held its entry"
        os.close(fd)
        assert await asyncio.wait_for(task, timeout=10) == 0
    assert locked.await_count == 1


@pytest.mark.asyncio
async def test_a_cancelled_wait_for_the_host_lock_leaves_it_free(monkeypatch) -> None:
    from server.code.app.index import entry_lock as el

    monkeypatch.setattr(el, "_POLL_S", 0.05)
    fd = _hold(entry_lock_path("acme", "code-web"))
    waiter = asyncio.create_task(entry_lock("acme", "code-web", wait=True).__aenter__())
    await asyncio.sleep(0.2)
    waiter.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await waiter
    os.close(fd)
    await asyncio.sleep(0.2)  # a thread still blocked in flock would take it now
    async with entry_lock("acme", "code-web", wait=False):
        pass


@pytest.mark.asyncio
async def test_scip_full_holds_the_lock_for_the_whole_entry() -> None:
    from server.cli import code_scip

    async def locked(args, org, ns, cfg):
        with pytest.raises(EntryLockHeld):
            async with entry_lock(org, ns, wait=False):
                pass
        return 0

    args = argparse.Namespace(org="acme", namespace="code-web")
    with (
        patch("server.core.ch.get_client", return_value=AsyncMock()),
        patch.object(code_scip, "_repo_cfg", return_value=_Cfg("code-web")),
        patch.object(code_scip, "_scip_full_locked", locked),
    ):
        assert await code_scip._scip_full(args) == 0


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("producer", "extra", "excluded"),
    [
        ("go", (), ()),
        ("typescript", (), ()),
        ("python", ("typescript",), ()),
        # no worker runs a clang tier the entry excludes
        ("python", (), ("clang",)),
    ],
)
async def test_scip_full_skips_an_entry_that_does_not_run_the_clang_tier(
    producer, extra, excluded, capsys
) -> None:

    from server.cli import code_scip
    from server.code.app.index.producer_inference import TREE_KEY, tree_scope

    cfg = repo_config(
        org="acme",
        namespace="code-web",
        scip_producer=producer,
        scip_extra_producers=extra,
        scip_excluded_producers=excluded,
    )
    build = Mock(side_effect=AssertionError("scip-clang ran on an entry without the clang tier"))
    args = argparse.Namespace(org="acme", namespace="code-web")
    head = "a" * 40
    repo = AsyncMock()
    repo.get_states.return_value = {"git_head": head, TREE_KEY: f"{head}:{tree_scope(cfg)}:"}
    with (
        patch("server.code.store.index.CodeRepo", return_value=repo),
        patch.object(code_scip, "_scip_full_paths", build),
    ):
        assert await code_scip._scip_full_locked(args, "acme", "code-web", cfg) == 0
    assert "code-web: the entry does not run the clang tier" in capsys.readouterr().out


@pytest.mark.asyncio
async def test_scip_full_judges_the_head_it_builds_not_the_branch_tip(capsys) -> None:
    """scip-full builds `git_head`. A branch tip that adds the first root manifest is the
    commit a worker indexes, so it must not admit the clang tier for a build of the head."""
    from server.cli import code_scip
    from server.code.app.index import gitrepo, producer_inference
    from server.code.app.index.producer_inference import TREE_KEY, tree_scope

    cfg = repo_config(org="acme", namespace="code-web", scip_producer="python", git_branch="main")
    build = Mock(
        side_effect=AssertionError("scip-full built the head for a tier only the tip calls for")
    )
    tip_tree = AsyncMock(return_value=["clang"])
    args = argparse.Namespace(org="acme", namespace="code-web")
    head = "a" * 40
    repo = AsyncMock()
    repo.get_states.return_value = {"git_head": head, TREE_KEY: f"{head}:{tree_scope(cfg)}:"}
    with (
        patch("server.code.store.index.CodeRepo", return_value=repo),
        patch.object(code_scip, "_scip_full_paths", build),
        patch.object(gitrepo, "head_sha", AsyncMock(return_value="b" * 40)),
        patch.object(producer_inference, "commit_producers", tip_tree),
    ):
        assert await code_scip._scip_full_locked(args, "acme", "code-web", cfg) == 0
    assert not tip_tree.await_count
    assert "code-web: the entry does not run the clang tier" in capsys.readouterr().out


@pytest.mark.parametrize(
    ("named", "why"),
    [
        ("checkout", "the go tier's checkout of acme/code-web"),
        ("link", "the go tier's checkout of acme/code-web"),
        ("checkout/src", "the go tier's checkout of acme/code-web"),
        ("shares-git", "the go tier's checkout of acme/code-web"),
        ("api", "the clang tier's checkout of acme/code-api"),
        ("idle", "the checkout of acme/code-idle"),
        ("checkout.clang", ""),
        ("mine", ""),
    ],
)
def test_scip_full_builds_in_no_checkout_another_tier_moves(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys, named: str, why: str
) -> None:
    """Go is the primary tier and the tree published with A calls for Go and C++. The Go
    worker moves its checkout without the entry lock scip-full holds, so a --checkout that
    leads there is refused before the build, as is another entry's, also one that runs no
    tier."""
    from server.cli import code_scip
    from server.code.app.index import scip_full
    from server.code.app.index.producer_inference import TREE_KEY, tree_scope
    from server.code.domain.index import repos
    from server.settings import settings

    go = tmp_path / "checkout"
    for name in ("checkout/src", "checkout.clang", "shares-git", "api", "idle", "mine", "bare.git"):
        (tmp_path / name).mkdir(parents=True)
    subprocess.run(["git", "init", "-q", str(go)], check=True)
    (tmp_path / "link").symlink_to(go, target_is_directory=True)
    (tmp_path / "shares-git" / ".git").symlink_to(go / ".git", target_is_directory=True)
    (tmp_path / "scip-clang").touch()
    monkeypatch.setattr(settings, "code_scip_clang_path", str(tmp_path / "scip-clang"))
    monkeypatch.setattr(compiler_tier, "unsandboxed_skip", lambda *_a, **_k: "")
    web, api, idle = (
        repo_config(
            org="acme",
            namespace=f"code-{name}",
            git_dir=str(tmp_path / "bare.git"),
            scip_producer=producer,
            scip_checkout_dir=str(tmp_path / checkout),
        )
        for name, producer, checkout in (
            ("web", "go", "checkout"),
            ("api", "clang", "api"),
            ("idle", "none", "idle"),
        )
    )
    monkeypatch.setattr(repos, "configured_repos", lambda: [web, api, idle])
    build = AsyncMock(side_effect=scip_full.FullIndexFailed(1, "the build ran"))
    monkeypatch.setattr(scip_full, "full_index", build)
    head, repo = "a" * 40, AsyncMock()
    repo.get_states.return_value = {
        "git_head": head,
        TREE_KEY: f"{head}:{tree_scope(web)}:go,clang",
    }
    args = argparse.Namespace(checkout=str(tmp_path / named), jobs=0, apply_delta="", keep_delta="")
    with patch("server.code.store.index.CodeRepo", return_value=repo):
        code = asyncio.run(code_scip._scip_full_locked(args, "acme", "code-web", web))
    assert (code, build.await_count) == ((2, 0) if why else (1, 1))
    assert why in capsys.readouterr().err


@pytest.mark.parametrize("named", ["b.python", "b.python/src", "shares-git"])
def test_a_tier_checkout_its_own_tier_refuses_is_refused_by_hand_too(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, named: str
) -> None:
    """C's edited clone lies in B's Python checkout, so B's Python tier does not take that
    tree. A's scip-full or manual Python pass, given it, a folder in it or a tree on its
    `.git`, would write C's files over: it does not take it either."""
    from server.code.domain.index import repos

    tree = tmp_path / "b.python"
    for name in ("b.python/sub", "b.python/src", "shares-git"):
        (tmp_path / name).mkdir(parents=True)
    subprocess.run(["git", "init", "-q", str(tree)], check=True)
    (tmp_path / "shares-git" / ".git").symlink_to(tree / ".git", target_is_directory=True)
    a, b, c = (
        repo_config(
            org="acme",
            namespace=f"code-{name}",
            git_dir=str(tmp_path / "bare.git"),
            scip_producer=producer,
            scip_checkout_dir=str(tmp_path / checkout),
        )
        for name, producer, checkout in (
            ("a", "clang", "a"),
            ("b", "go", "b"),
            ("c", "typescript", "b.python/sub"),
        )
    )
    monkeypatch.setattr(repos, "configured_repos", lambda: [a, b, c])
    assert compiler_tier.shared_tree(b, "python")
    # B's own manual Python pass, given the tree its tier refuses, included
    for cfg, producer in ((a, "clang"), (a, "python"), (b, "python")):
        why = compiler_tier.others_tree(cfg, producer, tmp_path / named)
        assert "holds the checkout or the mirror of an entry" in why


@pytest.mark.parametrize("named", ["mine", "mine/pkg", "link", "worktree/pkg"])
@pytest.mark.parametrize("inner", ["checkout", "mirror", "link", "ignored", "own-mirror"])
def test_a_tree_named_by_hand_that_holds_an_entry_s_path_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, named: str, inner: str
) -> None:
    """`mine` is a clone no tier works in. Another entry's checkout or mirror, or the link to
    it, lies in it. A forced checkout writes every path its commit tracks, one git ignores
    today included, so scip-full and the manual Python pass take neither `mine` nor a folder
    in it."""
    from server.code.domain.index import repos

    mine = tmp_path / "mine"
    subprocess.run(["git", "init", "-q", str(mine)], check=True)
    commit = ("-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "a", "--allow-empty")
    subprocess.run(["git", "-C", str(mine), *commit], check=True)
    if named.startswith("worktree"):
        add = ("worktree", "add", "-q", "--detach", str(tmp_path / "worktree"))
        subprocess.run(["git", "-C", str(mine), *add], check=True)
        mine = tmp_path / "worktree"
    (tmp_path / "link").symlink_to(mine, target_is_directory=True)
    (mine / "pkg").mkdir()
    at = {"checkout": str(mine / "sub"), "mirror": str(tmp_path / "bare.git")}
    if inner == "ignored":
        (mine / ".gitignore").write_text("sub/\n")
    elif inner == "link":
        (mine / "sub").symlink_to(tmp_path / "elsewhere", target_is_directory=True)
    elif "mirror" in inner:
        at = {"checkout": str(tmp_path / "idle"), "mirror": str(mine / "sub.git")}
    web = repo_config(
        org="acme",
        namespace="code-web",
        scip_producer="go",
        scip_checkout_dir=str(tmp_path / "web"),
        git_dir=at["mirror"] if inner == "own-mirror" else str(tmp_path / "web.git"),
    )
    idle = repo_config(
        org="acme",
        namespace="code-idle",
        scip_producer="none",
        scip_checkout_dir=at["checkout"],
        git_dir=str(tmp_path / "bare.git") if inner == "own-mirror" else at["mirror"],
    )
    monkeypatch.setattr(repos, "configured_repos", lambda: [web, idle])
    for producer in ("clang", "python"):
        why = compiler_tier.others_tree(web, producer, tmp_path / named)
        assert "holds the checkout or the mirror of an entry" in why


def test_the_loom_checkout_that_keeps_its_mirrors_in_var_can_be_named_by_hand(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A source install indexes the clone it runs from, with every mirror and checkout under
    its `var/`, which Loom's repository ignores and never tracks. One elsewhere in it, or
    the same layout in another repository, is refused."""
    from server.code.domain.index import repos

    install, other = tmp_path / "loom", tmp_path / "other"
    for tree in (install, other):
        subprocess.run(["git", "init", "-q", str(tree)], check=True)
        (tree / "var" / "code_repos").mkdir(parents=True)
    monkeypatch.setattr(compiler_tier, "REPO_ROOT", install.resolve())

    def why(tree: Path, under: str) -> str:
        cfg = repo_config(
            org="o",
            namespace="code-loom",
            git_dir=str(tree / under / "loom.git"),
            scip_checkout_dir=str(tree / under / "checkout"),
        )
        monkeypatch.setattr(repos, "configured_repos", lambda: [cfg])
        return compiler_tier.others_tree(cfg, "python", tree)

    assert why(install, "var/code_repos") == ""
    for tree, under in ((install, "repos"), (install, "variants"), (other, "var/code_repos")):
        assert "holds the checkout or the mirror of an entry" in why(tree, under)


@pytest.mark.asyncio
@pytest.mark.parametrize("producer", ["go", "none"])
async def test_scip_full_skips_an_entry_that_can_never_run_clang_before_its_first_index(
    producer, capsys
) -> None:
    """An entry whose configuration rules the clang tier out (excluded, or `none`) is
    skipped as a success before scip-full reads any state, also while `git_head` is unset."""
    from server.cli import code_scip

    cfg = repo_config(
        org="acme", namespace="code-web", scip_producer=producer, scip_excluded_producers=("clang",)
    )
    repo = AsyncMock()
    repo.get_states.return_value = {}
    repo.get_state.return_value = ""
    build = Mock(side_effect=AssertionError("scip-full went on to build"))
    args = argparse.Namespace(org="acme", namespace="code-web")
    with (
        patch("server.core.ch.get_client", return_value=AsyncMock()),
        patch("server.code.store.index.CodeRepo", return_value=repo),
        patch.object(code_scip, "_repo_cfg", return_value=cfg),
        patch.object(code_scip, "_scip_full_paths", build),
    ):
        assert await code_scip._scip_full(args) == 0
    assert "code-web: the entry does not run the clang tier" in capsys.readouterr().out
    assert not repo.get_states.await_count and not repo.get_state.await_count


@pytest.mark.asyncio
async def test_scip_full_judges_the_clang_tier_on_the_head_it_reads_under_the_lock(
    monkeypatch, capsys
) -> None:
    """The head has a root CMakeLists.txt when scip-full starts. While it waits for the
    entry lock, the ingest pass lands a head without one. scip-full judges the head it
    reads once it holds the lock and builds nothing."""
    from server.cli import code_scip
    from server.code.app.index import entry_lock as el
    from server.code.app.index.producer_inference import TREE_KEY, tree_scope

    cfg = repo_config(org="acme", namespace="code-web")
    old, new = "a" * 40, "b" * 40
    rows = {"git_head": old, TREE_KEY: f"{old}:{tree_scope(cfg)}:clang"}
    repo = AsyncMock()
    repo.get_states.side_effect = lambda _o, _n, keys: {k: rows[k] for k in keys if k in rows}
    repo.get_state.side_effect = lambda _o, _n, key: rows.get(key, "")
    held = el.entry_lock

    @contextlib.asynccontextmanager
    async def moved_while_waiting(org, ns, *, wait):
        async with held(org, ns, wait=wait):
            rows.update({"git_head": new, TREE_KEY: f"{new}:{tree_scope(cfg)}:python"})
            yield

    monkeypatch.setattr(el, "entry_lock", moved_while_waiting)
    build = Mock(side_effect=AssertionError("scip-full went on to build"))
    args = argparse.Namespace(org="acme", namespace="code-web")
    with (
        patch("server.core.ch.get_client", return_value=AsyncMock()),
        patch("server.code.store.index.CodeRepo", return_value=repo),
        patch.object(code_scip, "_repo_cfg", return_value=cfg),
        patch.object(code_scip, "_scip_full_paths", build),
    ):
        assert await code_scip._scip_full(args) == 0
    assert "code-web: the entry does not run the clang tier" in capsys.readouterr().out


@pytest.mark.asyncio
async def test_scip_full_runs_a_clang_entry() -> None:

    from server.cli import code_scip

    cfg = repo_config(org="acme", namespace="code-web", scip_producer="clang")
    locked = AsyncMock(return_value=0)
    args = argparse.Namespace(org="acme", namespace="code-web")
    with (
        patch("server.core.ch.get_client", return_value=AsyncMock()),
        patch.object(code_scip, "_repo_cfg", return_value=cfg),
        patch.object(code_scip, "_scip_full_locked", locked),
    ):
        assert await code_scip._scip_full(args) == 0
    assert locked.await_count == 1


def test_cli_prints_the_path_the_workers_lock(capsys) -> None:
    from server.cli import code

    args = argparse.Namespace(org="acme", namespace="code-web")
    assert code._print_scip_lock_path(args) == 0
    assert capsys.readouterr().out.strip() == str(entry_lock_path("acme", "code-web").resolve())


@pytest.mark.skipif(shutil.which("flock") is None, reason="flock(1) not installed")
def test_shell_flock_and_python_exclude_each_other() -> None:
    import time

    from server.code.app.index.entry_lock import _acquire

    path = entry_lock_path("acme", "code-web")
    fd = asyncio.run(_acquire(path, wait=False))
    assert fd is not None
    try:
        held = subprocess.run(["flock", "-n", str(path), "true"], check=False)
        assert held.returncode == 1
    finally:
        os.close(fd)
    free = subprocess.run(["flock", "-n", str(path), "true"], check=False)
    assert free.returncode == 0
    # Waits for the lock: a probe below may hold it for an instant as it starts.
    proc = subprocess.Popen(["flock", "-w", "10", str(path), "sleep", "30"])
    try:
        # wait until the shell side holds it: a fixed sleep raced a slow spawn
        deadline = time.monotonic() + 10.0
        while subprocess.run(["flock", "-n", str(path), "true"], check=False).returncode == 0:
            assert proc.poll() is None, "flock exited before taking the lock"
            assert time.monotonic() < deadline, "the shell never took the lock"
            time.sleep(0.01)
        assert asyncio.run(_acquire(path, wait=False)) is None
    finally:
        proc.kill()
        proc.wait()


# -- the deployment-wide lease ---------------------------------------------------


@pytest.fixture
def no_clickhouse(monkeypatch):
    ch = FakeLockTable()
    ch.down = True
    monkeypatch.setattr("server.core.ch.get_client", lambda: ch)


@pytest.fixture
def keeper(monkeypatch):
    ch = FakeLockTable()
    monkeypatch.setattr("server.core.ch.get_client", lambda: ch)
    return ch


_NAME = "scip_entry:acme/code-web"


@pytest.mark.asyncio
async def test_another_hosts_pass_holds_the_entry_through_clickhouse(keeper) -> None:
    """The lock file is per host; two hosts exclude each other through the
    entry's key in the Keeper lock table."""
    keeper.seed(_NAME, "other-host:7:zz", ttl=120)
    with pytest.raises(EntryLockHeld):
        async with entry_lock("acme", "code-web", wait=False):
            pass
    assert keeper.holder(_NAME) == "other-host:7:zz"
    # The host's own file lock was released on the way out.
    os.close(_hold(entry_lock_path("acme", "code-web")))


@pytest.mark.asyncio
async def test_the_entry_key_is_held_for_the_block_and_deleted_after(keeper) -> None:
    async with entry_lock("acme", "code-web", wait=False):
        assert keeper.keys[_NAME]["ttl"] == 180
    assert keeper.keys == {}


@pytest.mark.asyncio
async def test_no_clickhouse_fails_closed(no_clickhouse) -> None:
    """The host's file excludes nothing on another host: no lease, no pass."""
    from server.code.app.index.entry_lock import EntryLockUnavailable

    with pytest.raises(EntryLockUnavailable):
        async with entry_lock("acme", "code-web", wait=False):
            pytest.fail("ran without the deployment lease")
    assert not issubclass(EntryLockUnavailable, EntryLockHeld)
    # The host's file lock was released on the way out.
    os.close(_hold(entry_lock_path("acme", "code-web")))


@pytest.mark.asyncio
async def test_a_refused_lock_statement_fails_closed(keeper, monkeypatch) -> None:
    """A refusal (not a Keeper error) used to run the pass on the host lock alone."""
    from server.code.app.index.entry_lock import EntryLockUnavailable

    class Refusing(FakeLockTable):
        async def execute(self, sql, params=None, **kw):
            raise RuntimeError("Code: 497. DB::Exception: Not enough privileges. (ACCESS_DENIED)")

    ch = Refusing()
    monkeypatch.setattr("server.core.ch.get_client", lambda: ch)
    with pytest.raises(EntryLockUnavailable, match="ACCESS_DENIED"):
        async with entry_lock("acme", "code-web", wait=False):
            pytest.fail("ran without the deployment lease")


@pytest.mark.asyncio
async def test_a_cancelled_wait_for_the_entry_takes_no_key(keeper) -> None:
    keeper.seed(_NAME, "other-host:7:zz", ttl=120)

    async def full_pass() -> None:
        async with entry_lock("acme", "code-web", wait=True):
            pytest.fail("ran while another host held the entry")

    task = asyncio.create_task(full_pass())
    await asyncio.sleep(0.2)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    keeper.keys.clear()  # the other host finishes
    await asyncio.sleep(2.5)  # past the next poll a stray waiter would have made
    assert keeper.keys == {}


@pytest.mark.asyncio
async def test_a_lost_entry_lease_stops_the_pass(keeper, monkeypatch) -> None:
    from server.code.app.index import entry_lock as el

    monkeypatch.setattr(el, "entry_lease_ttl_s", lambda: 0.6)
    ran_on = False
    with pytest.raises(el.EntryLockLost):
        async with entry_lock("acme", "code-web", wait=False):
            keeper.keys[_NAME]["holder"] = "other-host:7:zz"  # taken over meanwhile
            await asyncio.sleep(3)
            ran_on = True
    assert not ran_on
    with pytest.raises(el.EntryLockLost):
        lease = HeldLease()
        lease.lost = True
        token = el._current.set(lease)  # type: ignore[arg-type]
        try:
            el.check_held()
        finally:
            el._current.reset(token)


@pytest.mark.asyncio
async def test_scip_full_reports_a_lock_it_could_not_take_after_waiting(capsys) -> None:
    from server.cli import code_scip

    fd = _hold(entry_lock_path("acme", "code-web"))
    calls: list[bool] = []

    @contextlib.asynccontextmanager
    async def _never(org, ns, *, wait):
        calls.append(wait)
        raise EntryLockHeld(org, ns, "scip_entry:acme/code-web")
        yield  # pragma: no cover

    args = argparse.Namespace(org="acme", namespace="code-web")
    try:
        with (
            patch("server.core.ch.get_client", return_value=AsyncMock()),
            patch.object(code_scip, "_repo_cfg", return_value=_Cfg("code-web")),
            patch("server.code.app.index.entry_lock.entry_lock", _never),
        ):
            assert await code_scip._scip_full(args) == 1
    finally:
        os.close(fd)
    assert calls == [False, True]
    assert "entry lock:" in capsys.readouterr().err


@pytest.mark.parametrize("held", [False, True])
def test_entry_lock_wrapper_runs_the_command_or_reports_the_entry_held(held, tmp_path) -> None:
    import sys

    from server.cli import code_scip

    marker = tmp_path / "ran"
    args = argparse.Namespace(
        org="acme",
        namespace="code-web",
        tier="",
        command=["--", sys.executable, "-c", f"open({str(marker)!r}, 'w').write('x')"],
    )
    fd = _hold(entry_lock_path("acme", "code-web")) if held else None
    try:
        rc = asyncio.run(code_scip._entry_locked(args))
    finally:
        if fd is not None:
            os.close(fd)
    if held:
        assert rc == code_scip.ENTRY_HELD_EXIT and not marker.exists()
    else:
        assert rc == 0 and marker.exists()


def test_entry_lock_wrapper_runs_nothing_without_the_lease(no_clickhouse, tmp_path) -> None:
    import sys

    from server.cli import code_scip

    marker = tmp_path / "ran"
    args = argparse.Namespace(
        org="acme",
        namespace="code-web",
        tier="",
        command=[sys.executable, "-c", f"open({str(marker)!r}, 'w').write('x')"],
    )
    assert asyncio.run(code_scip._entry_locked(args)) == 1
    assert not marker.exists()


class _Health:
    """The tier-health rows `entry-lock --tier` writes."""

    writes: list[tuple[str, str]] = []

    async def get_state(self, org: str, ns: str, key: str) -> str:
        return ""

    async def set_state(self, org: str, ns: str, key: str, value: str, detail: str = "") -> None:
        self.writes.append((key, value))


@pytest.mark.parametrize("held", [False, True])
def test_entry_lock_with_a_tier_records_the_commands_exit_while_holding_the_entry(
    held, monkeypatch
) -> None:
    import json
    import sys

    from server.cli import code_scip

    monkeypatch.setattr(_Health, "writes", [])
    monkeypatch.setattr("server.code.store.index.CodeRepo", _Health)
    script = "import sys; print('scip-python: Could not resolve host: pypi.example'); sys.exit(2)"
    args = argparse.Namespace(
        org="acme", namespace="code-web", tier="python", command=[sys.executable, "-c", script]
    )
    fd = _hold(entry_lock_path("acme", "code-web")) if held else None
    try:
        rc = asyncio.run(code_scip._entry_locked(args))
    finally:
        if fd is not None:
            os.close(fd)
    if held:
        assert rc == code_scip.ENTRY_HELD_EXIT and _Health.writes == []
        return
    assert rc == 2
    ((key, value),) = _Health.writes
    assert key == "tier_health:python"
    assert json.loads(value)["kind"] == "network"


@pytest.mark.asyncio
async def test_entry_lock_with_a_tier_holds_its_checkout_but_hands_the_command_none(
    monkeypatch, tmp_path
) -> None:
    """While a pass holds the TypeScript checkout, `entry-lock --tier typescript` runs
    nothing and exits 75; otherwise it holds the checkout while its command runs (the
    command's own try at the lock fails), and a daemon the command leaves behind does
    not keep it."""
    import shlex
    import signal

    from server.cli import code_scip
    from server.code.app.index import git_locks
    from server.code.app.index.mirror_locks import try_lock

    cfg = repo_config(org="acme", namespace="code-web", scip_checkout_dir=str(tmp_path / "co"))
    checkout = tmp_path / "co.typescript"
    (checkout / ".git").mkdir(parents=True)
    monkeypatch.setattr("server.code.domain.index.repos.configured_repos", lambda: [cfg])
    monkeypatch.setattr(_Health, "writes", [])
    monkeypatch.setattr("server.code.store.index.CodeRepo", _Health)
    lock, pid = checkout / ".git" / git_locks.CHECKOUT_LOCK, tmp_path / "pid"
    try_it = (
        "import fcntl, os, sys; "
        "fcntl.flock(os.open(sys.argv[1], os.O_RDONLY), fcntl.LOCK_EX | fcntl.LOCK_NB)"
    )
    command = tmp_path / "command.sh"
    command.write_text(
        # exits 9 when it can take the checkout lock: the wrapper does not hold it
        f"{shlex.join([sys.executable, '-c', try_it, str(lock)])} 2>/dev/null && exit 9\n"
        f"sleep 30 >/dev/null 2>&1 &\necho $! > {shlex.quote(str(pid))}\n"
    )
    args = argparse.Namespace(
        org="acme", namespace="code-web", tier="typescript", command=["sh", str(command)]
    )
    async with git_locks.holding(checkout, "code_scip_ts_delta", at_once=True):
        assert await code_scip._entry_locked(args) == code_scip.ENTRY_HELD_EXIT
    assert not pid.exists() and _Health.writes == []
    try:
        assert await code_scip._entry_locked(args) == 0
        free = try_lock(str(lock))
        assert free is not None, "the command's daemon keeps the checkout"
        os.close(free)
    finally:
        if pid.exists():
            os.kill(int(pid.read_text()), signal.SIGKILL)


@pytest.mark.asyncio
async def test_entry_lock_with_a_tier_writes_nothing_in_a_clone_the_tier_refuses(
    monkeypatch, tmp_path
) -> None:
    """The lock is a file in the checkout's `.git`. At the sibling of a tier only the tree
    calls for someone keeps a clone: the command runs and the wrapper leaves that `.git` as
    it was."""
    from server.cli import code_scip
    from tests.unit.git_repo import git

    cfg = repo_config(org="acme", namespace="code-web", scip_checkout_dir=str(tmp_path / "co"))
    clone = tmp_path / "co.typescript"
    clone.mkdir()
    git(clone, "init", "-q")
    (clone / "notes.ts").write_text("export const mine = 1;\n")
    git(clone, "add", "notes.ts")
    monkeypatch.setattr("server.code.domain.index.repos.configured_repos", lambda: [cfg])
    monkeypatch.setattr(_Health, "writes", [])
    monkeypatch.setattr("server.code.store.index.CodeRepo", _Health)
    before, ran = sorted(os.listdir(clone / ".git")), tmp_path / "ran"
    args = argparse.Namespace(
        org="acme", namespace="code-web", tier="typescript", command=["touch", str(ran)]
    )
    assert await code_scip._entry_locked(args) == 0
    assert ran.exists() and sorted(os.listdir(clone / ".git")) == before


@pytest.mark.asyncio
async def test_entry_lock_with_a_tier_waits_for_another_entry_s_pass_in_a_shared_checkout(
    monkeypatch, tmp_path
) -> None:
    """Two entries name one checkout. The tier refuses the second entry's, but the tree is
    Loom's: while a pass of the first moves it the wrapper runs nothing and exits 75."""
    from server.cli import code_scip
    from server.code.app.index import compiler_tier, git_locks

    shared = str(tmp_path / "co")
    first, second = (
        repo_config(org="acme", namespace=ns, scip_checkout_dir=shared)
        for ns in ("code-api", "code-web")
    )
    checkout = tmp_path / "co.typescript"
    (checkout / ".git").mkdir(parents=True)
    monkeypatch.setattr("server.code.domain.index.repos.configured_repos", lambda: [first, second])
    monkeypatch.setattr("server.code.domain.index.repos.local_repos", lambda: [first, second])
    monkeypatch.setattr(_Health, "writes", [])
    monkeypatch.setattr("server.code.store.index.CodeRepo", _Health)
    assert "another entry" in compiler_tier.refused_tree(second, "typescript")
    ran = tmp_path / "ran"
    args = argparse.Namespace(
        org="acme", namespace="code-web", tier="typescript", command=["touch", str(ran)]
    )
    async with git_locks.holding(checkout, "code_scip_ts_delta", at_once=True):
        assert await code_scip._entry_locked(args) == code_scip.ENTRY_HELD_EXIT
    assert not ran.exists()
    assert await code_scip._entry_locked(args) == 0
    assert ran.exists()


_JVM_YIELD = ">> code-web: the code_scip_jvm_delta worker owns the jvm tier — skipping"
_PYTHON_YIELD = ">> code-web: the code_scip_py_delta worker owns the python tier — skipping"


class _Stored:
    """A store holding one failing `tier_health:<tier>` record, the worker's."""

    state: dict[str, str] = {}
    writes: list[str] = []

    async def get_state(self, org: str, ns: str, key: str) -> str:
        return self.state.get(key, "")

    async def set_state(self, org: str, ns: str, key: str, value: str, detail: str = "") -> None:
        self.writes.append(key)
        self.state[key] = value


_STORED_ERROR = "harness exit 1: boom"


def _locked_run(monkeypatch, tier: str, lines: list[str], rc: int) -> str:
    """Run `entry-lock --tier` over a command printing `lines` and exiting `rc`, with
    a failing record stored for `tier`; returns the record after it."""
    import sys
    from datetime import UTC, datetime

    from server.cli import code_scip
    from server.code.domain.index import tier_health

    key = tier_health.state_key(tier)
    stored = tier_health.failed(None, tier, _STORED_ERROR, datetime(2026, 1, 1, tzinfo=UTC))
    monkeypatch.setattr(_Stored, "state", {key: stored.to_json()})
    monkeypatch.setattr(_Stored, "writes", [])
    monkeypatch.setattr("server.code.store.index.CodeRepo", _Stored)
    script = f"import sys; print(*{lines!r}, sep='\\n'); sys.exit({rc})"
    args = argparse.Namespace(
        org="acme", namespace="code-web", tier=tier, command=[sys.executable, "-c", script]
    )
    assert asyncio.run(code_scip._entry_locked(args)) == rc
    return _Stored.state[key]


def _assert_record_unchanged(tier: str, after: str) -> None:
    from server.code.domain.index import tier_health

    assert _Stored.writes == []
    parsed = tier_health.parse(tier, after)
    assert parsed is not None and parsed.failing and parsed.failed_passes == 1
    assert parsed.error == _STORED_ERROR


def test_a_yielding_jvm_upload_records_nothing(monkeypatch) -> None:
    """A run whose last line is the JVM worker's yield line, exiting 0, leaves the
    worker's failing record as it was: the run built nothing, so it proves nothing."""
    after = _locked_run(monkeypatch, "jvm", ["reading the entry", _JVM_YIELD], 0)
    _assert_record_unchanged("jvm", after)


def test_a_yielding_python_upload_records_nothing(monkeypatch) -> None:
    """The line run_python_delta.sh prints when its worker owns the entry: the same."""
    after = _locked_run(monkeypatch, "python", [_PYTHON_YIELD], 0)
    _assert_record_unchanged("python", after)


def test_a_clean_exit_without_a_yield_records_ok(monkeypatch) -> None:
    from server.code.domain.index import tier_health

    after = _locked_run(monkeypatch, "jvm", ["jvm delta built"], 0)
    parsed = tier_health.parse("jvm", after)
    assert parsed is not None and parsed.state == "ok"


def test_a_yield_line_not_last_records_ok(monkeypatch) -> None:
    """Only the last line yields: a run that printed the line and went on is a run."""
    from server.code.domain.index import tier_health

    after = _locked_run(monkeypatch, "jvm", [_JVM_YIELD, "jvm delta built"], 0)
    parsed = tier_health.parse("jvm", after)
    assert parsed is not None and parsed.state == "ok"


def test_a_failed_exit_with_a_yield_line_records_failing(monkeypatch) -> None:
    from server.code.domain.index import tier_health

    after = _locked_run(monkeypatch, "jvm", [_JVM_YIELD], 1)
    assert _Stored.writes == ["tier_health:jvm"]
    parsed = tier_health.parse("jvm", after)
    assert parsed is not None and parsed.failing and parsed.failed_passes == 2


@pytest.mark.parametrize("tier", ["", "python"])
def test_entry_lock_wrapper_kills_the_command_group_when_the_lease_is_lost(
    keeper, monkeypatch, tmp_path, tier
) -> None:
    """The command's own children die with it: a harness's scip-python and its
    uploader must write nothing after the wrapper reports the loss, its tier record
    included."""
    import threading
    import time

    from server.cli import code_scip
    from server.code.app.index import entry_lock as el

    monkeypatch.setattr(el, "entry_lease_ttl_s", lambda: 0.6)
    monkeypatch.setattr(code_scip, "_ENTRY_STOP_GRACE_S", 60.0)
    pidfile = tmp_path / "child.pid"
    # A grandchild that ignores SIGTERM: killed at once, no grace to write in.
    script = f"trap '' TERM; sleep 60 & echo $! > {pidfile}; wait"
    args = argparse.Namespace(
        org="acme", namespace="code-web", tier=tier, command=["sh", "-c", script]
    )
    monkeypatch.setattr(_Health, "writes", [])
    monkeypatch.setattr("server.code.store.index.CodeRepo", _Health)

    def take_over() -> None:
        while _NAME not in keeper.keys:
            time.sleep(0.01)
        keeper.keys[_NAME]["holder"] = "other-host:7:zz"

    threading.Thread(target=take_over, daemon=True).start()
    t0 = time.monotonic()
    assert asyncio.run(code_scip._entry_locked(args)) == 3
    assert time.monotonic() - t0 < 10
    grandchild = int(pidfile.read_text())
    for _ in range(50):
        try:
            os.kill(grandchild, 0)
        except ProcessLookupError:
            break
        time.sleep(0.05)
    else:
        pytest.fail("the command's child outlived the lost lease")
    assert _Health.writes == []


# -- a lost lease publishes nothing ------------------------------------------------


@contextlib.contextmanager
def _inside_lease(lease: HeldLease):
    from server.code.app.index import entry_lock as el

    token = el._current.set(lease)  # type: ignore[arg-type]
    try:
        yield
    finally:
        el._current.reset(token)


class _IndexRepo:
    """The rows and watermarks a pass would publish; `on_read` runs at the
    pass's first read, after the loop's own checks."""

    supports_round_reads = True

    def __init__(self, on_read=lambda: None) -> None:
        self.on_read = on_read
        self.inserted: list[str] = []
        self.states: list[str] = []

    async def live_symbols_for_paths(self, *a, **k):
        self.on_read()
        return {}

    async def live_edges_for_paths(self, *a, **k):
        return {}

    async def chunk_spans_for_paths(self, *a, **k):
        return {}

    async def insert_rows(self, table, rows) -> None:
        self.inserted.append(table)

    async def set_state(self, org, ns, key, value, detail="") -> None:
        self.states.append(key)

    async def scip_stale_marks(self, org: str, ns: str, tier: str) -> set[str]:
        return set()


def _delta() -> Any:
    from server.code.app.index.scip_delta import ScipDelta

    return ScipDelta.model_validate(
        {
            "commit": "c" * 40,
            "files": [
                {
                    "path": "src/a.cpp",
                    "symbols": [{"qualified_name": "f", "line_start": 1, "line_end": 2}],
                }
            ],
            "features": ["ctor_calls"],
        }
    )


@pytest.mark.asyncio
async def test_apply_delta_publishes_rows_and_watermarks_while_held(monkeypatch) -> None:
    from server.code.app.index import scip_delta

    monkeypatch.setattr(scip_delta, "_indexable_prefixes", lambda *a: ())
    monkeypatch.setattr(scip_delta, "_path_refusal", lambda *a: lambda p: False)
    repo = _IndexRepo()
    with _inside_lease(HeldLease()):
        await scip_delta.apply_delta(repo, "acme", "code-web", _delta(), tier="clang")  # type: ignore[arg-type]
    assert repo.inserted and repo.states


@pytest.mark.asyncio
async def test_a_lease_lost_mid_round_publishes_no_row_or_watermark(monkeypatch) -> None:
    """The loss lands after the round's checks and reads; the insert still checks."""
    from server.code.app.index import scip_delta
    from server.code.app.index.entry_lock import EntryLockLost

    monkeypatch.setattr(scip_delta, "_indexable_prefixes", lambda *a: ())
    monkeypatch.setattr(scip_delta, "_path_refusal", lambda *a: lambda p: False)
    lease = HeldLease()
    repo = _IndexRepo(on_read=lambda: setattr(lease, "lost", True))
    with _inside_lease(lease), pytest.raises(EntryLockLost):
        await scip_delta.apply_delta(repo, "acme", "code-web", _delta(), tier="clang")  # type: ignore[arg-type]
    assert repo.inserted == [] and repo.states == []


@pytest.mark.asyncio
async def test_the_base_unknown_watermark_reset_runs_under_the_entry_lease() -> None:
    """The reset used to run after the block, where no lease was checked."""
    from server.code.workers import scip_delta as w

    lease = HeldLease()
    repo = _IndexRepo()

    async def run_repo(repo, cfg, result):
        lease.lost = True  # lost while the harness ran
        raise compiler_tier.BaseUnknown("base gone")

    async def take(name, **_):
        return lease

    with (
        patch("server.core.leases.take", take),
        patch("server.code.store.index.CodeRepo", return_value=repo),
        patch(
            "server.code.domain.index.repos.configured_repos",
            return_value=[_Cfg("code-web")],
        ),
        patch.object(compiler_tier, "worker_owns", AsyncMock(return_value=True)),
        patch.object(w, "_run_repo", run_repo),
    ):
        res = await w.run_pass()
    assert repo.states == []
    assert res.errors and "EntryLockLost" in res.errors[0]


def test_entry_lock_wrapper_hands_its_command_the_lease_holder(keeper, tmp_path) -> None:
    """The command's uploads name the holder, so the server can fence them."""
    import sys

    from server.cli import code_scip
    from server.core import leases

    out = tmp_path / "holder"
    script = f"import os; open({str(out)!r}, 'w').write(os.environ['LOOM_ENTRY_LEASE_HOLDER'])"
    seen: list[bool] = []

    async def run() -> int:
        real = code_scip._run_while_held

        async def spy(command, **kw):
            rc = await real(command, **kw)
            seen.append(await leases.held_by(_NAME, out.read_text()))
            return rc

        with patch.object(code_scip, "_run_while_held", spy):
            args = argparse.Namespace(
                org="acme", namespace="code-web", tier="", command=[sys.executable, "-c", script]
            )
            return await code_scip._entry_locked(args)

    assert asyncio.run(run()) == 0
    assert seen == [True]  # the holder the command got is the one the store names
    assert not asyncio.run(leases.held_by(_NAME, out.read_text()))  # released after

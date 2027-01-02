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
from datetime import datetime
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, patch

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


def _store() -> AsyncMock:
    """A code store whose state rows are all unset: no batch names itself under its tier's
    `applying_key`, so a pass's claim finds none whose apply began."""
    return AsyncMock(
        get_state=AsyncMock(return_value=""), get_state_entry=AsyncMock(return_value=None)
    )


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
async def test_scip_full_claims_the_c_tiers_rows_from_its_apply_to_its_end() -> None:
    """`loom code scip-full` runs under the C++ tier's claim, as the worker's pass does: its
    apply takes the rows, a C++ batch of the entry is held from there, and the rows are
    free once the command ends."""
    from server.cli import code_scip
    from server.code.app.index import entry_lock as el

    async def locked(args, org, ns, cfg):
        async with el.batch_held("clang", org, ns):  # the run builds: a batch applies
            pass
        await el.claim_tier_rows(_store(), org, ns)  # its apply
        with pytest.raises(EntryLockHeld):
            async with el.batch_held("clang", org, ns):
                pass
        return 0

    args = argparse.Namespace(org="acme", namespace="code-web")
    with (
        patch("server.core.ch.get_client", return_value=AsyncMock()),
        patch.object(code_scip, "_repo_cfg", return_value=_Cfg("code-web")),
        patch.object(code_scip, "_scip_full_locked", locked),
    ):
        assert await code_scip._scip_full(args) == 0
    async with el.batch_held("clang", "acme", "code-web"):
        pass


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("producer", "extra"),
    [("go", ()), ("typescript", ()), ("python", ("typescript",))],
)
async def test_scip_full_skips_an_entry_another_tier_owns(producer, extra, capsys) -> None:

    from server.cli import code_scip

    cfg = repo_config(
        org="acme", namespace="code-web", scip_producer=producer, scip_extra_producers=extra
    )
    locked = AsyncMock(return_value=0)
    args = argparse.Namespace(org="acme", namespace="code-web")
    with (
        patch("server.core.ch.get_client", return_value=AsyncMock()),
        patch.object(code_scip, "_repo_cfg", return_value=cfg),
        patch.object(code_scip, "_scip_full_locked", locked),
    ):
        assert await code_scip._scip_full(args) == 0
    assert not locked.await_count, "scip-clang ran on an entry another compiler tier owns"
    assert f"its compiler tier is {producer}" in capsys.readouterr().out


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

    async def scip_newest_symbol(self, org: str, ns: str) -> int:
        return 0

    async def scip_last_rows(self, org: str, ns: str, paths: list[str]) -> dict[str, Any]:
        return {}

    async def chunk_spans_for_paths(self, *a, **k):
        return {}

    async def insert_rows(self, table, rows) -> None:
        self.inserted.append(table)

    async def set_state(self, org, ns, key, value, detail="") -> None:
        self.states.append(key)

    async def scip_stale_marks(self, org: str, ns: str, tier: str) -> set[str]:
        return set()

    async def get_state(self, org: str, ns: str, key: str) -> str:
        return ""  # no state row: no uploaded batch began its apply (`applying_key`)

    async def get_state_entry(self, org: str, ns: str, key: str) -> None:
        return None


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


# ---------------------------------------------------------------------------
# A native pass and an uploaded batch of its tier never write an entry's rows at once
# ---------------------------------------------------------------------------


def _watermark_row(repo: AsyncMock, row: dict[str, Any]) -> None:
    """`repo` answers the watermark's row with `row`, and an `applying_key` with none: no
    batch named itself there."""

    async def entry(org: str, ns: str, key: str) -> dict[str, Any] | None:
        return None if key.endswith("_applying") else row

    repo.get_state_entry.side_effect = entry


async def _blocked(claim: Any) -> bool:
    """Whether `claim` is still waiting a moment after it started."""
    try:
        await asyncio.wait_for(claim, timeout=0.05)
    except TimeoutError:
        return True
    return False


@pytest.mark.asyncio
async def test_a_pass_claims_its_tiers_rows_at_its_first_apply_until_its_run_ends() -> None:
    """While it builds, a pass claims nothing and a batch of its tier applies; from its
    first apply to the end of its run a batch is held, and a pass's apply of another
    entry or a second apply of its own claims nothing more."""
    from server.code.app.index import entry_lock as el

    async with el.tier_rows("scip_commit_go", "o", "n"):
        async with el.batch_held("go", "o", "n"):  # the pass builds
            pass
        await el.claim_tier_rows(_store(), "o", "other")
        await el.claim_tier_rows(_store(), "o", "n")  # its first apply
        await el.claim_tier_rows(_store(), "o", "n")
        with pytest.raises(EntryLockHeld):
            async with el.batch_held("go", "o", "n"):
                pass
        async with el.batch_held("go", "o", "other"), el.batch_held("typescript", "o", "n"):
            pass
    async with el.batch_held("go", "o", "n"):
        pass


@pytest.mark.asyncio
async def test_a_pass_s_first_apply_waits_while_a_batch_of_its_tier_holds_the_rows(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.code.app.index import entry_lock as el

    monkeypatch.setattr(el, "_POLL_S", 0.01)
    async with el.tier_rows("scip_commit_ts", "o", "n"):
        async with el.batch_held("typescript", "o", "n"):
            apply = asyncio.ensure_future(el.claim_tier_rows(_store(), "o", "n"))
            assert await _blocked(asyncio.shield(apply))
        await asyncio.wait_for(apply, timeout=1)
        with pytest.raises(EntryLockHeld):
            async with el.batch_held("typescript", "o", "n"):
                pass


@pytest.mark.asyncio
async def test_a_pass_waiting_for_a_batch_stops_at_its_deadline(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.code.app.index import entry_lock as el
    from server.workers import pass_context

    monkeypatch.setattr(el, "_POLL_S", 0.01)
    monkeypatch.setattr(pass_context, "stop_requested", lambda: True)
    async with el.tier_rows("scip_commit_py", "o", "n"), el.batch_held("python", "o", "n"):
        with pytest.raises(pass_context.PassStopped):
            await el.claim_tier_rows(_store(), "o", "n")
    async with el.batch_held("python", "o", "n"):  # the pass never took the rows
        pass


@pytest.mark.asyncio
async def test_a_tier_pass_runs_each_entry_under_its_claim(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`run_tier` runs each entry inside `tier_rows` for the tier's watermark: the entry's
    apply claims its rows, and they are free once the run ends."""
    from server.code.app.index import entry_lock as el
    from server.code.workers.scip_py_delta import CodeScipPyDeltaResult

    held: list[bool] = []

    async def run_repo(repo: Any, cfg: Any, result: Any) -> None:
        await el.claim_tier_rows(repo, cfg.org, cfg.namespace)
        try:
            async with el.batch_held("python", cfg.org, cfg.namespace):
                held.append(False)
        except EntryLockHeld:
            held.append(True)

    cfg = repo_config(org="o", namespace="n")
    with (
        patch("server.code.store.index.CodeRepo", return_value=_store()),
        patch("server.code.domain.index.repos.configured_repos", return_value=[cfg]),
        patch.object(compiler_tier, "worker_owns", AsyncMock(return_value=True)),
        patch.object(compiler_tier.erasing, "being_erased", AsyncMock(return_value=False)),
        patch.object(compiler_tier, "_record_success", AsyncMock()),
    ):
        await compiler_tier.run_tier(
            "code_scip_py_delta", "python", "scip_commit_py", CodeScipPyDeltaResult(), run_repo
        )
    assert held == [True]
    async with el.batch_held("python", "o", "n"):
        pass


@pytest.mark.asyncio
@pytest.mark.parametrize("moved", [False, True], ids=["unmoved", "moved"])
async def test_a_pass_whose_watermark_a_batch_moved_while_it_built_applies_nothing(
    moved: bool,
) -> None:
    """The pass read the watermark's row before it built (`read_watermark`). A batch of
    its tier that published while it built wrote a later row: the pass's first apply takes
    the claim, finds that row and gives the build up, whose rows are older than the
    batch's. The claim holds to the end of the run either way."""
    from server.code.app.index import entry_lock as el

    repo = _store()
    _watermark_row(repo, {"value": "a" * 40, "version": 5})
    cfg = repo_config(org="o", namespace="n")
    async with el.tier_rows("scip_commit_ts", "o", "n"):
        await compiler_tier.read_watermark(repo, cfg, "scip_commit_ts")
        async with el.batch_held("typescript", "o", "n"):  # the pass builds: a batch publishes
            if moved:
                _watermark_row(repo, {"value": "b" * 40, "version": 9})
        claim = el.claim_tier_rows(repo, "o", "n")
        with pytest.raises(el.BuildSuperseded) if moved else contextlib.nullcontext():
            await claim
        with pytest.raises(EntryLockHeld):
            async with el.batch_held("typescript", "o", "n"):
                pass


# the version of the `applying_key` row: the batch named itself then
_NAMED_AT = 10**18
_MINUTE = 60 * 10**9


class _Applying:
    """The watermark a pass read, the batch the `applying_key` of a tier names with the
    commit beside it, that batch's status (no record for None), how many of its `total`
    parts are still stored, the version of each file's newest compiler row, and of each
    file's newest TypeScript mark row. The record's producer is the key's tier's, or
    `producer`, an upload of another tier sent under the ID since; with `landed` the
    watermark records the move of the attempt the key names."""

    def __init__(
        self,
        key: str,
        batch: str,
        status: str | None,
        parts: int,
        total: int,
        producer: str = "",
        *,
        landed: bool = False,
    ) -> None:
        self.key, self.batch, self.status, self.parts, self.total = key, batch, status, parts, total
        self.producer, self.landed = producer, landed
        self.writes: list[tuple[str, Any, int | None]] = []
        # `b.ts` inside the servers' clock margin before the key, `c.ts` before it
        self.rows = {
            "a.ts": _NAMED_AT + 1,
            "b.ts": _NAMED_AT - _MINUTE // 2,
            "c.ts": _NAMED_AT - 2 * _MINUTE,
            "x.py": _NAMED_AT + 1,
        }
        # `d.ts`'s mark ended since the key named the batch, its rows unchanged
        self.marks = {"d.ts": _NAMED_AT + 1, "e.ts": _NAMED_AT - 2 * _MINUTE}

    async def set_state(
        self, org: str, ns: str, key: str, value: str, detail: str = "", **kw: Any
    ) -> None:
        self.writes.append((key, value, kw.get("past")))

    async def set_states(self, org: str, ns: str, rows: dict[str, str]) -> None:
        self.writes.append(("marks", rows, None))

    async def get_state_entry(self, org: str, ns: str, key: str) -> dict[str, Any] | None:
        from server.code.domain.index.compiler_tiers import moved_detail, named_detail

        if key.endswith("_applying"):
            detail = named_detail("c" * 40, None)
            named = {"value": self.batch, "detail": detail, "version": _NAMED_AT}
            return named if key == self.key else None
        if self.landed:
            return {"value": "c" * 40, "version": 5, "detail": moved_detail(self.batch, "")}
        return {"value": "b" * 40, "version": 5}

    async def get_state(self, org: str, ns: str, key: str) -> str:
        return self.batch if key == self.key else ""

    async def get_scip_batch(self, org: str, ns: str, batch_id: str) -> dict[str, Any] | None:
        from server.code.domain.index.compiler_tiers import TIERS, applying_key

        if batch_id != self.batch or self.status is None:
            return None
        # the producer of the key's tier, as the batch that named itself there uploaded
        producer = self.producer or next(
            t.producer for t in TIERS if applying_key(t.watermark_key) == self.key
        )
        record = {"status": self.status, "total_parts": self.total, "producer": producer}
        return {"batch_id": batch_id, **record}

    async def scip_paths_written_since(
        self, org: str, ns: str, version: int, tier: str, *, limit: int, after: str
    ) -> list[str]:
        from server.code.domain.index.compiler_tiers import owns_path

        held = (p for p, at in self.rows.items() if at >= version and owns_path(tier, p))
        return sorted(p for p in held if p > after)[:limit]

    async def scip_marks_written_since(
        self, org: str, ns: str, tier: str, version: int, *, limit: int, after: str
    ) -> list[str]:
        held = (p for p, at in self.marks.items() if at >= version and tier == "typescript")
        return sorted(p for p in held if p > after)[:limit]

    async def scip_parts_received(self, org: str, ns: str, batch_id: str, total: int) -> int:
        return self.parts if batch_id == self.batch else 0


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("key", "status", "parts", "held"),
    [
        ("scip_commit_ts_applying", "pending", 2, True),
        ("scip_commit_ts_applying", "pending", 1, True),
        ("scip_commit_ts_applying", "pending", 0, True),
        ("scip_commit_ts_applying", None, 0, True),
        ("scip_commit_ts_applying", "failed", 2, True),
        ("scip_commit_ts_applying", "applied", 2, False),
        ("scip_commit_ts_applying", "pass", 0, False),
        ("scip_commit_py_applying", "pending", 2, False),
        ("", "", 0, False),
        ("scip_commit_ts_applying", "applied", 2, True),
        ("scip_commit_ts_applying", "applied", 2, False),
        ("scip_commit_ts_applying", "failed", 2, False),
        ("scip_commit_ts_applying", "failed", 2, False),
        ("scip_commit_ts_applying", "pass", 0, False),
    ],
    ids=["pending", "a-part-expired", "parts-expired", "record-expired", "failed", "applied"]
    + ["a-pass-unmoved", "another-tier", "none", "another-tier-s-record"]
    + ["another-tier-s-record-after-the-move", "another-tier-s-failed-record-after-the-move"]
    + ["failed-after-the-move", "a-pass-after-the-move"],
)
async def test_a_pass_builds_nothing_past_a_batch_of_its_tier_whose_apply_began(
    key: str, status: str | None, parts: int, held: bool, request: pytest.FixtureRequest
) -> None:
    """The batch its tier's `applying_key` names began its apply. While that batch is
    pending with every part in, its rows may stand under a watermark that does not vouch
    for them, and the pass's claim gives the build up. Once its parts or its record
    expired no apply pass takes it again, nor once it was recorded failed with the key
    naming it still, as a batch whose parts no apply takes is: the claim marks stale, at the commit the key holds beside the ID, each file of the tier with a
    row written since the key named it, from the servers' clock margin before, which a
    later batch's move leaves in force, clears the watermark, one version past the row
    the pass built from, and the key, so the next pass indexes in full, and gives the
    build up. The claim also marks each file whose mark of the tier was written since, as
    an apply that finds a file's rows unchanged ends its mark and writes no row. A native
    pass's apply that its move did not follow is marked the same way, and the claim gives
    the key up and goes on; one whose move landed, as the watermark's row names it beside
    its commit, owes nothing, and the claim gives its key up alone. Once a batch is
    applied the claim gives the key up, which the
    batch did not, and goes on, as it does for another tier's batch or none. The claim
    holds to the end of the run either way. A record of another tier's producer, an upload
    sent under the ID since, is not the attempt the key names, whose parts it replaced: it
    reads expired, applied or not, until the watermark records that attempt's move, which
    then owes nothing, that upload failed or not, and the claim gives the key up. So it does
    where an upload of the batch's own tier failed after that move."""
    from server.code.app.index import entry_lock as el
    from server.code.domain.index.compiler_tiers import PASS_APPLY

    case = request.node.callspec.id
    retiered = case == "another-tier-s-record"
    landed = case.endswith("-after-the-move")
    batch = PASS_APPLY + "c" * 40 if status == "pass" else "b1" if key else ""
    producer = "scip-python" if case.startswith("another-tier-s") else ""
    repo = _Applying(key, batch, status, parts, total=2, producer=producer, landed=landed)
    cfg = repo_config(org="o", namespace="n")
    async with el.tier_rows("scip_commit_ts", "o", "n"):
        await compiler_tier.read_watermark(repo, cfg, "scip_commit_ts")  # type: ignore[arg-type]
        expired = held and (parts < 2 or status in ("failed", "pass") or retiered)
        raised = el.BatchExpired if expired else el.BatchPending
        with pytest.raises(raised) if held else contextlib.nullcontext():
            await el.claim_tier_rows(repo, "o", "n")  # type: ignore[arg-type]
        with pytest.raises(EntryLockHeld):
            async with el.batch_held("typescript", "o", "n"):
                pass
    ended = {"scip_stale:typescript:d.ts": "c" * 40}
    marks = {"scip_stale:typescript:a.ts": "c" * 40, "scip_stale:typescript:b.ts": "c" * 40}
    given_up = [("scip_commit_ts_applying", "", None)]
    cleared = [("marks", ended, None), ("marks", marks, None), ("scip_commit_ts", "", 5)]
    expected = [*cleared, *given_up] if expired else given_up if status == "applied" else []
    if status == "pass":
        expected = [("marks", ended, None), ("marks", marks, None), *given_up]
    if landed:  # the move of the attempt the key names landed: the claim gives the key up
        expected = given_up
    assert repo.writes == expected


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("status", "parts", "claimed"),
    [
        ("pending", 0, True),
        ("pending", 2, False),
        ("pass", 0, True),
        ("applied", 2, False),
        (None, 0, True),
        ("pass", 0, True),
    ],
    ids=["parts-expired", "live", "a-pass-unmoved", "applied", "record-expired", "a-pass-moved"],
)
async def test_a_current_pass_claims_an_apply_no_pass_takes_again(
    status: str | None, parts: int, claimed: bool, request: pytest.FixtureRequest
) -> None:
    """A pass that finds its tier current at the watermark's commit builds and moves
    nothing, and claims the tier's rows only for an apply the `applying_key` names that
    owes its move and no pass applies again: a native pass's apply its move did not
    follow, or an uploaded batch whose parts or record expired after it wrote rows, as
    one that lost its lease leaves them. The claim marks the files the apply may have
    written, and for a batch clears the watermark and the key, so the next pass indexes
    in full. A native pass's apply whose move landed, as the watermark's row names it
    beside its commit, its key not given up, is claimed too: the claim gives the key up
    and marks nothing. A batch pending with every part in is live: the pass leaves it to
    its own apply and move, as it does an applied batch's key."""
    from server.code.app.index import entry_lock as el
    from server.code.domain.index.compiler_tiers import PASS_APPLY

    landed = request.node.callspec.id == "a-pass-moved"
    batch = PASS_APPLY + "c" * 40 if status == "pass" else "b1"
    repo = _Applying("scip_commit_ts_applying", batch, status, parts, total=2, landed=landed)
    cfg = repo_config(org="o", namespace="n")
    async with el.tier_rows("scip_commit_ts", "o", "n"):
        await compiler_tier.read_watermark(repo, cfg, "scip_commit_ts")  # type: ignore[arg-type]
        expired = claimed and status != "pass"
        with pytest.raises(el.BatchExpired) if expired else contextlib.nullcontext():
            await el.claim_unmoved_apply(repo, "o", "n", "scip_commit_ts")  # type: ignore[arg-type]
        with pytest.raises(EntryLockHeld) if claimed else contextlib.nullcontext():
            async with el.batch_held("typescript", "o", "n"):
                pass
    ended = {"scip_stale:typescript:d.ts": "c" * 40}
    marks = {"scip_stale:typescript:a.ts": "c" * 40, "scip_stale:typescript:b.ts": "c" * 40}
    given_up = ("scip_commit_ts_applying", "", None)
    cleared = [("marks", ended, None), ("marks", marks, None), ("scip_commit_ts", "", 5)]
    if not claimed:
        assert repo.writes == []
    elif landed:
        assert repo.writes == [given_up]
    else:
        assert repo.writes == [*(cleared if expired else cleared[:2]), given_up]


@pytest.mark.asyncio
async def test_a_pass_names_its_apply_once_and_its_move_gives_the_name_up() -> None:
    """A native pass's first apply names it under its tier's `applying_key` after the
    claim, once; its move gives the name up, once. Outside a pass, for another entry, or
    for an apply of the commit the watermark the pass built from holds, whose rows that
    watermark vouches for, neither writes. While the name holds, the detail of the pass's
    move names the apply, as a batch's move names its attempt; none otherwise."""
    from server.code.app.index import entry_lock as el
    from server.code.domain.index.compiler_tiers import PASS_APPLY, moved_detail

    repo = _Applying("", "", None, 0, total=0)
    commit = "c" * 40
    cfg = repo_config(org="o", namespace="n")
    await el.name_pass_apply(repo, "o", "n", commit)  # type: ignore[arg-type]
    async with el.tier_rows("scip_commit_ts", "o", "n"):
        await compiler_tier.read_watermark(repo, cfg, "scip_commit_ts")  # type: ignore[arg-type]
        await el.claim_tier_rows(repo, "o", "n")  # type: ignore[arg-type]
        await el.name_pass_apply(repo, "o", "other", commit)  # type: ignore[arg-type]
        await el.name_pass_apply(repo, "o", "n", "b" * 40)  # type: ignore[arg-type]
        assert el.pass_move_detail("o", "n") == ""
        for _ in range(2):
            await el.name_pass_apply(repo, "o", "n", commit)  # type: ignore[arg-type]
        assert el.pass_move_detail("o", "n") == moved_detail(PASS_APPLY + commit, "")
        assert el.pass_move_detail("o", "other") == ""
        for _ in range(2):
            await el.give_pass_apply_up(repo, "o", "n")  # type: ignore[arg-type]
        assert el.pass_move_detail("o", "n") == ""
    named = ("scip_commit_ts_applying", PASS_APPLY + commit, None)
    assert repo.writes == [named, ("scip_commit_ts_applying", "", None)]


class _Restamping(_Applying):
    """The watermark at the target, stamped before the pass's stamp, and a file row of the
    target newer than it. `pending` answers the reads of the pending batches in turn, its
    last answer again after it. With `upload`, a batch of the tier takes the rows right
    after the first of them, names itself under the `applying_key` before its first row,
    and is held before its move."""

    def __init__(self, *, upload: bool, pending: list[set[str]]) -> None:
        super().__init__("scip_commit_ts_applying", "", "pending", 2, total=2)
        self.upload, self.pending = upload, list(pending)

    async def get_state_entry(self, org: str, ns: str, key: str) -> dict[str, Any] | None:
        from datetime import datetime

        if key.endswith("_applying"):
            return await super().get_state_entry(org, ns, key)
        stamped = datetime(2026, 1, 1)
        return {"value": "b" * 40, "version": 5, "detail": "", "updated_at": stamped}

    async def paths_written_after(self, *a: Any, limit: int, other_than: str = "") -> list[str]:
        return [] if other_than else ["a.ts"]

    async def pending_scip_producers(self, org: str, ns: str) -> set[str]:
        from server.code.app.index import entry_lock as el

        answer = self.pending.pop(0) if len(self.pending) > 1 else self.pending[0]
        if self.upload and not self.batch:
            async with el.batch_held("typescript", "o", "n"):
                self.batch = "b1"
        return answer


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("upload", "pending", "claimed", "written"),
    [
        (False, [set()], True, True),
        (True, [set()], True, False),
        (False, [{"typescript"}], False, False),
        (False, [set(), {"typescript"}], True, False),
    ],
    ids=["quiet", "upload-after-the-first-read", "pending", "complete-under-the-claim"],
)
async def test_a_restamp_claims_its_tiers_rows_before_it_writes(
    upload: bool, pending: list[set[str]], claimed: bool, written: bool
) -> None:
    """A current pass restamps its watermark under its tier's claim, which it takes once
    its first read of the pending batches finds none of its tier. An upload whose apply
    began after that read, and whose move waits, holds the restamp, which would read the
    batch's older edges current. A batch pending at the first read returns it before the
    claim, which would wait out its apply, or hold it off, only to give up, and one whose
    last part arrived since is found by the read under the claim. Without one the restamp
    writes, one version past the row it read, and a batch waits for the run's end."""
    from server.code.app.index import entry_lock as el

    repo = _Restamping(upload=upload, pending=pending)
    cfg = repo_config(org="o", namespace="n")
    stamp, target = datetime(2026, 1, 2), "b" * 40
    async with el.tier_rows("scip_commit_ts", "o", "n"):
        await compiler_tier.read_watermark(repo, cfg, "scip_commit_ts")  # type: ignore[arg-type]
        restamp = compiler_tier.restamp_current(
            repo,  # type: ignore[arg-type]
            cfg,
            "typescript",
            "scip_commit_ts",
            target,
            stamp,
        )
        with pytest.raises(el.BatchPending) if upload else contextlib.nullcontext():
            await restamp
        with pytest.raises(EntryLockHeld) if claimed else contextlib.nullcontext():
            async with el.batch_held("typescript", "o", "n"):
                pass
    assert repo.writes == ([("scip_commit_ts", target, 5)] if written else [])


@pytest.mark.asyncio
@pytest.mark.parametrize("moved", [False, True], ids=["unmoved", "moved"])
async def test_a_native_move_that_applied_nothing_claims_the_tier_first(
    monkeypatch: pytest.MonkeyPatch, moved: bool
) -> None:
    """A pass whose window held no change of its tier applies nothing, and its move still
    ends and writes marks (`mark_uncovered`): it takes the claim before them, so a batch
    waits from there, and a batch that published since the pass read the watermark
    supersedes the move, which then writes no mark and leaves the batch's watermark."""
    from server.code.app.index import entry_lock as el
    from server.code.app.index import scip_delta

    marked = AsyncMock()
    monkeypatch.setattr(scip_delta, "mark_uncovered", marked)
    repo = _store()
    _watermark_row(repo, {"value": "a" * 40, "version": 5})
    cfg = repo_config(org="o", namespace="n")
    async with el.tier_rows("scip_commit_ts", "o", "n"):
        await compiler_tier.read_watermark(repo, cfg, "scip_commit_ts")
        if moved:  # a batch published while the pass read its window
            _watermark_row(repo, {"value": "b" * 40, "version": 9})
        move = scip_delta.move_watermark(
            repo, "o", "n", "typescript", "c" * 40, stamp=datetime(2026, 1, 1), past=5
        )
        with pytest.raises(el.BuildSuperseded) if moved else contextlib.nullcontext():
            await move
        assert (marked.await_count, repo.set_state.await_count) == ((0, 0) if moved else (1, 1))
        with pytest.raises(EntryLockHeld):
            async with el.batch_held("typescript", "o", "n"):
                pass


_PARTS = ["1" * 64, "2" * 64]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("status", "stored", "copies_differ", "producer", "expected"),
    [
        ("pending", ["3" * 64, _PARTS[1]], False, "typescript", True),
        ("applied", ["3" * 64, _PARTS[1]], True, "typescript", True),
        ("failed", ["3" * 64, _PARTS[1]], False, "typescript", True),
        ("applied", _PARTS[:1], False, "typescript", False),
        ("applied", ["3" * 64], True, "typescript", False),
        ("applied", ["3" * 64, _PARTS[1]], False, "typescript", False),
        ("applied", _PARTS, True, "typescript", False),
        ("pending", _PARTS, False, "typescript", False),
        (None, ["3" * 64, _PARTS[1]], False, "typescript", False),
        ("pending", ["3" * 64, _PARTS[1]], False, "python", False),
    ],
    ids=["pending", "not-yet-pending", "failed", "a-part-expired", "one-of-a-replaced-one-s"]
    + [
        "sent-again-once-expired",
        "applied-again",
        "left-to-apply-again",
        "no-record",
        "another-tier-s",
    ],
)
async def test_a_batch_that_moved_is_replaced_once_a_stored_part_holds_other_bytes(
    status: str | None, stored: list[str], copies_differ: bool, producer: str, expected: bool
) -> None:
    """`code.scip_ingest` stores a part before it writes the batch's record pending again, so a
    batch still recorded applied is replaced too where the copies of a part differ. One whose
    parts expired is not, sent again or not, nor one that holds the parts it applied."""
    from server.code.app.index import entry_lock as el
    from server.code.domain.index.compiler_tiers import MovedAttempt
    from server.code.domain.index.scip_jobs import parts_digest

    repo = AsyncMock()
    record = {"status": status, "total_parts": 2, "producer": producer}
    repo.get_scip_batch.return_value = record if status else None
    repo.scip_part_hashes.return_value = [
        {"seq": seq, "payload_hash": h} for seq, h in enumerate(stored)
    ]
    repo.scip_part_replaced.return_value = copies_differ
    moved = MovedAttempt("b1", parts_digest(_PARTS), _NAMED_AT, "c" * 40)
    assert await el.replaced(repo, "o", "n", "scip_commit_ts", moved) is expected


@pytest.mark.asyncio
@pytest.mark.parametrize("gone", [False, True], ids=["stored-still", "replaced"])
async def test_the_claim_looks_at_the_batch_a_put_back_pass_kept(
    monkeypatch: pytest.MonkeyPatch, gone: bool
) -> None:
    """A pass moved over a batch and stopped before it looked at its parts. The next one took
    that batch on in its own key, and its move was put back to the first pass's, which names
    no batch. The claim after it finds the batch in that key."""
    from server.code.app.index import entry_lock as el
    from server.code.domain.index.compiler_tiers import PASS_APPLY, MovedAttempt, moved_detail

    before = MovedAttempt("b0", "0" * 64, _NAMED_AT, "a" * 40)
    repo = _store()
    detail = moved_detail(PASS_APPLY + "b" * 40, "")
    _watermark_row(repo, {"value": "b" * 40, "version": 7, "detail": detail})
    marks = AsyncMock()
    monkeypatch.setattr(el, "replaced", AsyncMock(return_value=gone))
    monkeypatch.setattr(el, "mark_unmoved_rows", marks)
    commit = "c" * 40
    named = el.NamedBatch(PASS_APPLY + commit, commit, "expired", _NAMED_AT, over=before)
    kept = await el.mark_reopened_rows(repo, "o", "n", "scip_commit_ts", named)
    assert [c.args[4].batch_id for c in marks.await_args_list] == (["b0"] if gone else [])
    assert kept == (None if gone else before)


@pytest.mark.asyncio
@pytest.mark.parametrize("gone", [[], ["b1"], ["b0"], ["b0", "b1"]], ids=str)
async def test_the_claim_looks_at_the_batch_a_failed_one_moved_over_too(
    monkeypatch: pytest.MonkeyPatch, gone: list[str]
) -> None:
    """A batch moved the watermark, its run stopped before it looked at the parts of the batch
    before it, which its key keeps, and it was recorded failed. The next writer marks the files
    of each of the two an upload replaced a part of, and keeps the one that moved, or else the
    one before it, to look at again once its own write lands."""
    from server.code.app.index import entry_lock as el
    from server.code.domain.index.compiler_tiers import MovedAttempt, moved_detail

    before = MovedAttempt("b0", "0" * 64, _NAMED_AT - _MINUTE, "a" * 40)
    moved = MovedAttempt("b1", "1" * 64, _NAMED_AT, "b" * 40)
    repo = _store()
    detail = moved_detail("b1", "1" * 64, since=_NAMED_AT)
    _watermark_row(repo, {"value": "b" * 40, "version": 5, "detail": detail})
    parts = AsyncMock(side_effect=lambda *a: a[-1].batch_id in gone)
    marks = AsyncMock()
    monkeypatch.setattr(el, "replaced", parts)
    monkeypatch.setattr(el, "mark_unmoved_rows", marks)
    named = el.NamedBatch("b1", "b" * 40, "", _NAMED_AT, "1" * 64, over=before)
    kept = await el.mark_reopened_rows(repo, "o", "n", "scip_commit_ts", named)
    assert sorted(c.args[4].batch_id for c in marks.await_args_list) == gone
    assert kept == next((m for m in (moved, before) if m.batch_id not in gone), None)


def test_a_kept_attempt_reads_back_past_a_field_a_later_release_adds() -> None:
    from server.code.domain.index.compiler_tiers import (
        MovedAttempt,
        cleared_detail,
        moved_attempt_of,
        named_detail,
        named_over_of,
    )

    over = MovedAttempt("b0", "0" * 64, _NAMED_AT, "a" * 40)
    detail = named_detail("b" * 40, None, over=over)
    assert named_over_of(detail) == over
    assert named_over_of(detail.replace('"over":{', '"over":{"later":1,')) == over
    assert named_over_of(named_detail("b" * 40, None)) is None
    cleared = cleared_detail("module failure", over)
    assert moved_attempt_of({"value": "", "detail": cleared}) == over
    assert cleared_detail("module failure", None) == "module failure"
    assert moved_attempt_of({"value": "", "detail": "module failure"}) is None


@pytest.mark.asyncio
async def test_a_second_clear_keeps_the_batch_the_first_one_kept() -> None:
    """A full run that fails after its watermark was cleared has the next pass clear it again
    (`restart_full`): the batch whose record the first clear took is kept in the second's
    row too, while its parts are those it applied."""
    from server.code.app.index import entry_lock as el
    from server.code.domain.index.compiler_tiers import MovedAttempt, cleared_detail

    repo = _store()
    repo.get_scip_batch.return_value = None  # its record expired: nothing replaced its parts
    kept = cleared_detail("module failure", MovedAttempt("b0", "0" * 64, _NAMED_AT, "a" * 40))
    _watermark_row(repo, {"value": "", "version": 5, "detail": kept})
    cfg = repo_config(org="o", namespace="n")
    async with el.tier_rows("scip_commit_go", "o", "n"):
        await compiler_tier.read_watermark(repo, cfg, "scip_commit_go")
        await el.claim_tier_rows(repo, "o", "n")
        await el.clear_watermark(repo, "o", "n", "scip_commit_go", detail="module failure", past=5)
    (cleared,) = repo.set_state.await_args_list
    assert cleared.args[2:4] == ("scip_commit_go", "") and cleared.kwargs["detail"] == kept


@pytest.mark.asyncio
@pytest.mark.parametrize("full", [False, True], ids=["a-window", "a-full-run"])
async def test_only_a_full_run_moves_over_a_batch_whose_part_was_replaced(
    monkeypatch: pytest.MonkeyPatch, full: bool
) -> None:
    """An upload replaces a part of the batch the watermark records after the pass's claim. A
    pass that applied a window puts the row back, its key naming the apply still, and is given
    up. A full run's move stands, as the next run would index the whole tree again: the files
    of the batch it did not apply itself are marked."""
    from server.code.app.index import entry_lock as el
    from server.code.domain.index.compiler_tiers import PASS_APPLY, moved_detail

    parts = AsyncMock(return_value=False)
    monkeypatch.setattr(el, "replaced", parts)
    repo, commit, stamp = _store(), "c" * 40, datetime(2026, 1, 1)
    repo.scip_marks_written_since.return_value = []
    repo.scip_paths_written_since.return_value = ["src/a.cpp", "utils/b.cpp"]
    row = {"value": "b" * 40, "version": 5, "updated_at": stamp}
    row["detail"] = moved_detail("b1", "d" * 64, since=_NAMED_AT)
    _watermark_row(repo, row)
    cfg = repo_config(org="o", namespace="n")
    async with el.tier_rows("scip_commit", "o", "n"):
        await compiler_tier.read_watermark(repo, cfg, "scip_commit")
        await el.claim_tier_rows(repo, "o", "n")
        await el.name_pass_apply(repo, "o", "n", commit)
        parts.return_value = True
        repo.set_state.reset_mock()
        applied = {"src/a.cpp"} if full else None
        with contextlib.nullcontext() if full else pytest.raises(el.BatchPending):
            await el.pass_move(
                repo, "o", "n", "scip_commit", commit, stamp=stamp, past=5, applied=applied
            )
    written = [(*c.args[2:4], c.kwargs.get("detail")) for c in repo.set_state.await_args_list]
    moved = ("scip_commit", commit, moved_detail(PASS_APPLY + commit, ""))
    after = ("scip_commit_applying", "", None) if full else ("scip_commit", "b" * 40, row["detail"])
    assert written == [moved, after]
    marked = [c.args[2] for c in repo.set_states.await_args_list]
    assert marked == ([{"scip_stale:clang:utils/b.cpp": "b" * 40}] if full else [])


@pytest.mark.asyncio
async def test_a_watermark_the_pass_wrote_itself_is_the_one_it_builds_from() -> None:
    """A Go pass clears the watermark for a module failure before it builds
    (`_clear_for_module_failure`): its apply finds the row it wrote, not a batch's."""
    from server.code.app.index import entry_lock as el
    from server.code.workers import scip_go_delta

    repo = _store()
    _watermark_row(repo, {"value": "a" * 40, "version": 5})
    repo.set_state.return_value = 7
    cfg = repo_config(org="o", namespace="n")
    async with el.tier_rows("scip_commit_go", "o", "n"):
        await compiler_tier.read_watermark(repo, cfg, "scip_commit_go")
        await scip_go_delta._clear_for_module_failure(repo, cfg, "a" * 40, [], 5)
        _watermark_row(repo, {"value": "", "version": 7})
        await el.claim_tier_rows(repo, "o", "n")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("error", "note"),
    [
        ("BuildSuperseded", "BUILD_SUPERSEDED"),
        ("BatchPending", "BATCH_PENDING"),
        ("BatchExpired", "BATCH_EXPIRED"),
    ],
    ids=["moved", "pending", "expired"],
)
async def test_a_tier_pass_whose_build_a_batch_superseded_skips_the_entry(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, error: str, note: str
) -> None:
    """A superseded build is no failure, nor one a batch waits to move past: the entry is
    skipped with its record kept, and the next pass builds from the batch's watermark. A
    watermark the claim cleared for a batch whose parts expired is skipped too, with a
    warning."""
    from server.code.app.index import entry_lock as el
    from server.code.workers.scip_py_delta import CodeScipPyDeltaResult

    caplog.set_level("INFO", logger="loom.code_index.compiler_tier")

    async def run_repo(repo: Any, cfg: Any, result: Any) -> None:
        raise getattr(el, error)("scip_commit_py")

    cfg = repo_config(org="o", namespace="n")
    record, success = AsyncMock(), AsyncMock()
    with (
        patch("server.code.store.index.CodeRepo"),
        patch("server.code.domain.index.repos.configured_repos", return_value=[cfg]),
        patch.object(compiler_tier, "worker_owns", AsyncMock(return_value=True)),
        patch.object(compiler_tier.erasing, "being_erased", AsyncMock(return_value=False)),
        patch.object(compiler_tier.tier_health, "record", record),
        patch.object(compiler_tier, "_record_success", success),
    ):
        result = await compiler_tier.run_tier(
            "code_scip_py_delta", "python", "scip_commit_py", CodeScipPyDeltaResult(), run_repo
        )
    assert result.skipped == [f"n: scip_commit_py {getattr(compiler_tier, note)}"]
    skips = [r for r in caplog.records if "skipped" in r.getMessage()]
    assert [r.levelname for r in skips] == ["WARNING" if error == "BatchExpired" else "INFO"]
    assert result.errors == []
    record.assert_not_awaited()
    success.assert_not_awaited()


# ---------------------------------------------------------------------------
# ... and so do they across processes: the tier's rows lease
# ---------------------------------------------------------------------------

_ROWS = "scip_rows:scip_commit_go:o/n"


@pytest.mark.asyncio
@pytest.mark.rows_lease
async def test_a_pass_waits_while_a_batch_of_another_process_holds_its_tiers_rows(
    keeper, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A batch that applies on another host holds the tier's rows of the entry in the
    lease store: a pass's first apply waits for it, and takes the rows, as a holder of its
    own, once that batch moved its watermark and gave them up."""
    from server.code.app.index import entry_lock as el

    monkeypatch.setattr(el, "_POLL_S", 0.01)
    keeper.seed(_ROWS, "apply-host:7:zz", ttl=180)
    async with el.tier_rows("scip_commit_go", "o", "n"):
        apply = asyncio.ensure_future(el.claim_tier_rows(_store(), "o", "n"))
        assert await _blocked(asyncio.shield(apply))
        del keeper.keys[_ROWS]  # the other host's batch moved and gave the rows up
        await asyncio.wait_for(apply, timeout=1)
        assert keeper.holder(_ROWS) not in (None, "apply-host:7:zz")
    assert keeper.keys == {}


@pytest.mark.asyncio
@pytest.mark.rows_lease
async def test_a_batch_stays_pending_while_a_pass_of_another_process_holds_its_tiers_rows(
    keeper, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A native pass on another host holds the tier's rows of the entry from its first
    apply to the end of its run: the apply worker applies nothing of a batch of that tier
    and moves no watermark, and the batch stays pending for its next pass."""
    from server.code.app.index import scip_delta
    from server.code.workers import scip_apply
    from tests.unit.scip_apply_fakes import FakeApplyRepo, pending_batch

    keeper.seed("scip_rows:scip_commit_py:clickhouse/code-x", "tier-host:3:yy", ttl=180)
    repo = FakeApplyRepo([pending_batch("code-x", "b1")])
    monkeypatch.setattr("server.code.store.index.CodeRepo", lambda: repo)
    monkeypatch.setattr(scip_delta, "apply_delta", applied := AsyncMock())
    result = scip_apply.CodeScipApplyResult()
    await scip_apply._run(result)
    assert (result.batches_applied, result.batches_held, result.errors) == (0, 1, [])
    applied.assert_not_awaited()
    assert (repo.states, repo.upserts) == ([], [])


@pytest.mark.asyncio
@pytest.mark.rows_lease
async def test_a_pass_and_a_batch_hold_the_rows_lease_as_holders_of_their_own(
    keeper, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The pass and the batch keep each other apart through the lease store alone, each
    take a holder of its own, as in two processes: while a batch holds the rows the pass's
    first apply waits, and once the pass took them a batch is refused at once and stays
    pending, until the pass's run ends."""
    from server.code.app.index import entry_lock as el

    monkeypatch.setattr(el, "_POLL_S", 0.01)
    async with el.tier_rows("scip_commit_go", "o", "n"):
        async with el.batch_held("go", "o", "n"):  # the pass builds: a batch applies
            batch = keeper.holder(_ROWS)
            apply = asyncio.ensure_future(el.claim_tier_rows(_store(), "o", "n"))
            assert await _blocked(asyncio.shield(apply))
        await asyncio.wait_for(apply, timeout=1)
        assert keeper.holder(_ROWS) not in (None, batch)
        with pytest.raises(EntryLockHeld, match=f"^o/n: rows lease held \\({_ROWS}\\)$"):
            async with el.batch_held("go", "o", "n"):
                pytest.fail("a batch applied under the pass's claim")
    assert keeper.keys == {}
    async with el.batch_held("go", "o", "n"):
        assert keeper.holder(_ROWS) not in (None, batch)


@pytest.mark.asyncio
@pytest.mark.rows_lease
@pytest.mark.parametrize("step", ["claim", "check_unmoved"])
async def test_a_pass_waits_out_a_lease_store_that_does_not_answer_for_a_moment(
    keeper, monkeypatch: pytest.MonkeyPatch, step: str
) -> None:
    """A lease store that does not answer at a pass's first apply, after a build that may
    have run for an hour, is retried as a held batch is: once it answers again the pass
    takes the rows and goes on, its build kept. A Go pass's read before it clears its
    watermark (`check_unmoved`) waits the same way, and holds the rows for the read only."""
    from server.code.app.index import entry_lock as el

    monkeypatch.setattr(el, "_POLL_S", 0.01)
    keeper.down = True
    async with el.tier_rows("scip_commit_go", "o", "n"):
        take = el.claim_tier_rows if step == "claim" else el.check_unmoved
        apply = asyncio.ensure_future(take(_store(), "o", "n"))
        assert await _blocked(asyncio.shield(apply))
        keeper.down = False
        await asyncio.wait_for(apply, timeout=1)
        assert (_ROWS in keeper.keys) == (step == "claim")
    assert keeper.keys == {}


@pytest.mark.asyncio
@pytest.mark.rows_lease
async def test_without_the_lease_store_a_batch_stays_pending_and_a_pass_fails(
    no_clickhouse, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A rows lease nobody could confirm is not held: the batch applies nothing and waits
    for the next pass, and a pass's first apply, once the store has not answered for as
    long as a lease lives, fails, as a pass whose entry lease cannot be taken does. Both
    name the rows lease, not the entry's."""
    from server.code.app.index import entry_lock as el
    from server.code.app.index.scip_delta import ScipDelta
    from server.code.workers import scip_apply

    monkeypatch.setattr(el, "_POLL_S", 0.01)
    monkeypatch.setattr(el, "entry_lease_ttl_s", lambda: 0.2)
    repo = AsyncMock()
    batch: Any = {"org": "o", "namespace": "n", "batch_id": "b1", "producer": "go"}
    delta = ScipDelta(commit="c" * 40)
    stats = await scip_apply._apply_held(
        repo, batch, delta, tier="go", at=None, digest="", stored=AsyncMock(return_value="")
    )
    assert stats is None
    assert repo.mock_calls == []
    async with el.tier_rows("scip_commit_go", "o", "n"):
        with pytest.raises(el.EntryLockUnavailable, match=f"^rows lease {_ROWS}: "):
            await asyncio.wait_for(el.claim_tier_rows(repo, "o", "n"), timeout=5)


@pytest.mark.asyncio
@pytest.mark.rows_lease
async def test_a_lost_rows_lease_stops_the_pass_and_keeps_its_entry_lease_s_check(
    keeper, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Under its entry lease, a pass's claim is checked beside it: a write checks both, a
    lost entry lease still stops it, and a lost rows lease stops it too and cancels the
    run, as a lost entry lease does."""
    from server.code.app.index import entry_lock as el
    from server.code.store.index import base as store_base

    entry = HeldLease("code_tier:go:o/n")
    with el.fenced(entry):  # type: ignore[arg-type]
        async with el.tier_rows("scip_commit_go", "o", "n"):
            await el.claim_tier_rows(_store(), "o", "n")
            assert el._current.get() is entry and store_base.write_fence.get() is el.check_held
            el.check_held()
            entry.lost = True
            with pytest.raises(el.EntryLockLost, match="^lease code_tier:go:o/n lost$"):
                el.check_held()
            entry.lost = False
            rows = el._claim.get().lease  # type: ignore[union-attr]
            rows.lost = True  # type: ignore[union-attr]
            with pytest.raises(el.EntryLockLost, match=f"^lease {_ROWS} lost$"):
                el.check_held()
            rows.lost = False  # type: ignore[union-attr]
    assert keeper.keys == {}
    monkeypatch.setattr(el, "entry_lease_ttl_s", lambda: 0.6)
    ran_on = False
    with pytest.raises(el.EntryLockLost, match=_ROWS):
        async with el.tier_rows("scip_commit_go", "o", "n"):  # ClickHouse-only: no entry lease
            await el.claim_tier_rows(_store(), "o", "n")
            assert store_base.write_fence.get() is el.check_held
            keeper.keys[_ROWS]["holder"] = "apply-host:7:zz"  # taken over meanwhile
            await asyncio.sleep(3)
            ran_on = True
    assert not ran_on and store_base.write_fence.get() is None


@pytest.mark.asyncio
@pytest.mark.rows_lease
async def test_a_batch_write_after_its_rows_lease_lapsed_names_the_rows_lease(
    keeper, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """A batch's writes are fenced by its rows lease (`batch_held`): one that finds the
    lease lapsed raises `EntryLockLost` naming that lease, not the entry's, and the batch
    waits for the next pass."""
    from server.code.app.index import entry_lock as el
    from server.code.app.index import scip_delta
    from server.code.app.index.scip_delta import ScipDelta
    from server.code.store.index import base as store_base
    from server.code.workers import scip_apply

    async def apply_delta(*_: Any, **__: Any) -> Any:
        el._current.get().lost = True  # type: ignore[union-attr]  # not renewed in time
        write = store_base.write_fence.get()
        assert write is not None
        write()  # the check a code-store write makes before it sends
        pytest.fail("a write went out after the batch's rows lease lapsed")

    monkeypatch.setattr(scip_delta, "apply_delta", apply_delta)
    batch: Any = {"org": "o", "namespace": "n", "batch_id": "b1", "producer": "go"}
    with caplog.at_level("WARNING", logger="loom.workers.code_scip_apply"):
        stats = await scip_apply._apply_held(
            _store(),
            batch,
            ScipDelta(commit="c" * 40),
            tier="go",
            at=None,
            digest="",
            stored=AsyncMock(return_value=""),
        )
    assert stats is None and keeper.keys == {}
    assert f"waits for its tier: lease {_ROWS} lost" in caplog.text
    assert "entry lease" not in caplog.text

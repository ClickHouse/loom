"""`loom migrate` applies its files under the provider fence: never while a model change
is pending, and with the configuration lock held until the files end."""

from __future__ import annotations

import argparse
import asyncio
import threading
from contextlib import asynccontextmanager
from unittest.mock import AsyncMock, Mock

import pytest

from server.cli import _ch, serve
from server.core import ch as core_ch
from server.core.ch import sequential_reads_active
from server.core.schema import migrate
from server.insights.store import provider_configuration, provider_lock


@pytest.fixture
def fence(monkeypatch: pytest.MonkeyPatch):
    client = AsyncMock()
    client.query_one.return_value = {"n": 1}
    monkeypatch.setattr(core_ch, "get_client", lambda: client)
    held: list[bool] = []

    @asynccontextmanager
    async def lock(*, wait_s: float = 5):
        assert wait_s == 7
        held.append(True)
        try:
            yield
        finally:
            held.pop()

    monkeypatch.setattr(provider_lock, "configuration_lock", lock)
    rows: list[dict] = []

    async def configurations(*, ch):
        assert ch is client and sequential_reads_active()
        return rows

    monkeypatch.setattr(provider_configuration, "configurations", configurations)
    return client, held, rows


@pytest.mark.parametrize("state", ["queued", "rebuilding", "validating", "failed"])
def test_a_pending_model_change_refuses_the_files(fence, state, capsys) -> None:
    client, held, rows = fence
    rows.append({"state": state})
    apply = Mock(return_value=0)
    assert _ch.run_fenced_migrations(apply, wait_s=7) == 1
    apply.assert_not_called()
    assert "A model change is pending" in capsys.readouterr().err
    client.disconnect.assert_awaited_once()


def test_the_files_run_with_the_lock_held(fence) -> None:
    client, held, _ = fence

    def apply() -> int:
        assert held and threading.current_thread() is not threading.main_thread()
        return 3

    assert _ch.run_fenced_migrations(apply, wait_s=7) == 3
    assert not held
    client.disconnect.assert_awaited_once()


def test_a_database_before_provider_configuration_takes_no_lock(fence) -> None:
    client, held, _ = fence
    client.query_one.return_value = {"n": 0}

    def apply() -> int:
        assert not held
        return 0

    assert _ch.run_fenced_migrations(apply, wait_s=7) == 0


def test_a_lock_held_elsewhere_refuses(fence, monkeypatch, capsys) -> None:
    @asynccontextmanager
    async def missed(**kwargs):
        raise provider_lock.ConfigurationLockUnavailable("provider_configuration_lock_unavailable")
        yield

    monkeypatch.setattr(provider_lock, "configuration_lock", missed)
    apply = Mock(return_value=0)
    assert _ch.run_fenced_migrations(apply, wait_s=7) == 1
    apply.assert_not_called()
    assert "loom provider-lock clear" in capsys.readouterr().err


@pytest.mark.asyncio
async def test_an_interrupt_waits_for_the_files_before_it_ends_the_block() -> None:
    """Released at Ctrl-C, the lock would let a rebuild start under a running file."""
    done = threading.Event()
    run = asyncio.ensure_future(asyncio.to_thread(lambda: done.wait(5) and 0))
    task = asyncio.ensure_future(_ch._to_the_end(run))
    await asyncio.sleep(0.01)
    task.cancel()
    await asyncio.sleep(0.01)
    assert not task.done()
    done.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert run.done()


@pytest.fixture
def runner(monkeypatch: pytest.MonkeyPatch, tmp_path):
    (tmp_path / "900_new.sql").write_text("SELECT 1;\n")
    monkeypatch.setattr(migrate, "client", lambda: object())
    monkeypatch.setattr(migrate, "_check_server", lambda args: None)
    monkeypatch.setattr(migrate, "_plain_install_refused", lambda ch: False)
    applied: dict[str, str] = {}
    monkeypatch.setattr(migrate, "applied_migrations", lambda ch: applied)
    monkeypatch.setattr(migrate, "_apply_pending", Mock(return_value=0))
    apply = Mock(return_value=0)
    monkeypatch.setattr(migrate, "_apply_under_lease", apply)
    return tmp_path, applied, apply


@pytest.mark.parametrize("flag", ["--status", "--dry-run"])
def test_a_read_only_run_needs_no_fence(runner, flag) -> None:
    mig_dir, _, apply = runner
    fence = Mock(side_effect=AssertionError)
    assert migrate.main(["--migrations-dir", str(mig_dir), flag], fence=fence) == 0
    fence.assert_not_called()
    apply.assert_not_called()


def test_nothing_pending_needs_no_fence(runner) -> None:
    mig_dir, applied, apply = runner
    applied["900_new.sql"] = ""
    fence = Mock(side_effect=AssertionError)
    assert migrate.main(["--migrations-dir", str(mig_dir)], fence=fence) == 0
    fence.assert_not_called()


def test_pending_files_apply_inside_the_fence(runner) -> None:
    mig_dir, _, apply = runner
    inside: list[bool] = []

    def fence(run):
        inside.append(True)
        try:
            return run()
        finally:
            inside.pop()

    apply.side_effect = lambda *a: 5 if inside else 0
    assert migrate.main(["--migrations-dir", str(mig_dir)], fence=fence) == 5


def test_loom_migrate_fences_with_the_boot_wait(monkeypatch) -> None:
    seen: dict = {}

    def main(argv, *, fence):
        seen["argv"] = argv
        return fence(lambda: 4)

    monkeypatch.setattr(migrate, "main", main)
    monkeypatch.setattr(_ch, "run_fenced_migrations", lambda apply, *, wait_s: (wait_s, apply()))
    ns = argparse.Namespace(
        status=False, dry_run=False, strict=False, target=12, migrations_dir=None
    )
    from server.settings import settings

    assert serve._cmd_migrate(ns) == (settings.boot_migrate_lease_wait_s, 4)
    assert seen["argv"] == ["--target", "12"]


@pytest.mark.asyncio
async def test_after_the_first_interrupt_ctrl_c_is_ignored(monkeypatch) -> None:
    """A second Ctrl-C would stop the loop and the lock's renewal under a running file."""
    import signal

    handlers: list = []
    monkeypatch.setattr(signal, "signal", lambda sig, h: handlers.append((sig, h)))
    done = threading.Event()
    run = asyncio.ensure_future(asyncio.to_thread(lambda: done.wait(5) and 0))
    task = asyncio.ensure_future(_ch._to_the_end(run))
    await asyncio.sleep(0.01)
    task.cancel()
    await asyncio.sleep(0.01)
    task.cancel()
    await asyncio.sleep(0.01)
    done.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert handlers == [(signal.SIGINT, signal.SIG_IGN)]


def test_an_unanswered_lock_store_names_its_cause(fence, monkeypatch, capsys) -> None:
    @asynccontextmanager
    async def unanswered(**kwargs):
        raise provider_lock.ConfigurationLockUnavailable("x") from OSError("keeper down")
        yield

    monkeypatch.setattr(provider_lock, "configuration_lock", unanswered)
    assert _ch.run_fenced_migrations(Mock(return_value=0), wait_s=7) == 1
    err = capsys.readouterr().err
    assert "keeper down" in err and "provider-lock clear" not in err

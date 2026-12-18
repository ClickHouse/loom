"""Windows sign-in, service identity and shutdown with a private home and real file locks."""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path
from unittest.mock import Mock

import pytest

from server.cli import _lite_windows as windows
from server.cli import lite
from server.cli import lite_service as service
from server.cli._paths import write_private


@pytest.fixture
def manager(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> windows.WindowsService:
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(lite, "_check_private", lambda data: None)
    python = tmp_path / "Program Files" / "python.exe"
    python.parent.mkdir()
    python.with_name("pythonw.exe").touch()
    monkeypatch.setattr(sys, "executable", str(python))
    result = service._manager()
    assert isinstance(result, windows.WindowsService)
    return result


def _args(action: str, data: Path, port: int) -> argparse.Namespace:
    return argparse.Namespace(
        subcommand=action,
        path=str(data),
        port=port,
        open=False,
        apply=False,
        restore_cleanup=False,
        follow=False,
    )


def test_windows_service_lifecycle(
    manager: windows.WindowsService,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    data = tmp_path / "Loom Ω & 100%"
    port = lite._free_port()
    url = f"http://127.0.0.1:{port}"
    monkeypatch.setenv("LOOM_JWT_SECRET", "keep-this-out-of-the-definition")
    monkeypatch.setattr(sys, "argv", ["clickhouse-loom-lite.exe"])
    shortcuts: list[Path | None] = []
    monkeypatch.setattr(windows, "_shortcut", shortcuts.append)
    starts: list[Path] = []
    locks: list[int] = []

    def spawn(python: Path) -> Mock:
        assert not locks
        starts.append(python)
        for directory in (manager.path.parent, data):
            fd = lite._lock(directory)
            assert fd is not None
            locks.append(fd)
        pid = 100 + len(starts)
        write_private(manager.pid, str(pid))
        write_private(data / "lite.json", json.dumps(dict(pid=pid, server_pid=77, url=url)))
        return Mock(pid=99, poll=lambda: None)

    def drain(seconds: float) -> None:
        assert manager.request.read_text() == manager.pid.read_text()
        assert not (data / "lite.stop").exists()
        manager.pid.unlink()
        manager.request.unlink()
        (data / "lite.json").unlink()
        while locks:
            os.close(locks.pop())

    monkeypatch.setattr(windows, "_spawn", spawn)
    monkeypatch.setattr(windows.time, "sleep", drain)
    monkeypatch.setattr(lite, "_running", lambda url: {"instance": "test:77", "status": "ok"})
    monkeypatch.setattr(lite, "_readiness", lambda url: (True, []))
    install = _args("install", data, port)
    try:
        assert service.run(install) == 0
        binary = Path(sys.executable).with_name("pythonw.exe")
        assert starts == shortcuts == [binary]
        assert "keep-this-out" not in manager.path.read_text()
        assert service._installed(manager) == service._Config(data, port)
        assert service.run(install) == 0 and starts == [binary]
        assert service.run(_args("status", tmp_path, 1)) == 0
        status = capsys.readouterr().out
        assert url in status and "PID: 101" in status and "Health: ok" in status
        assert service.run(_args("restart", tmp_path, 1)) == 0 and len(starts) == 2
        assert service.run(_args("stop", tmp_path, 1)) == 0 and not locks
        assert manager.path.exists() and shortcuts[-1] == binary
        assert service.run(_args("start", tmp_path, 1)) == 0 and len(starts) == 3
        write_private(data / "loom.key", "preserve")
        assert service.run(_args("uninstall", tmp_path, 1)) == 0 and not locks
        assert not manager.path.exists() and shortcuts[-1] is None
        assert (data / "loom.key").read_text() == "preserve"
    finally:
        for fd in locks:
            os.close(fd)


def test_stale_pid_cannot_stop_foreground_lite(
    manager: windows.WindowsService,
    tmp_path: Path,
) -> None:
    config = service._Config(tmp_path, 7777)
    write_private(manager.path, manager.definition(config))
    write_private(manager.pid, "13")
    write_private(tmp_path / "lite.json", json.dumps(dict(pid=13, server_pid=55, url=config.url)))
    assert manager.state().pid == 0
    manager.stop(manager.state())
    assert not manager.request.exists() and not (tmp_path / "lite.stop").exists()


def test_login_owns_the_pid_and_writes_both_streams(
    manager: windows.WindowsService,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    config = service._Config(tmp_path / "store", 7512)
    write_private(manager.path, manager.definition(config))
    monkeypatch.setattr(lite, "_WINDOWS", True)

    def supervisor(args: argparse.Namespace) -> int:
        assert manager.state().pid == os.getpid()
        assert args.path == str(config.data) and args.port == config.port
        assert manager.serve() == 0  # A second login cannot run two supervisors.
        for i in range(60):
            print(i)
        print("last message", file=sys.stderr)
        manager.request.touch()
        with pytest.raises(KeyboardInterrupt):
            lite._check_stop(config.data, args.service_stop)
        lite._check_stop(config.data)  # A foreground supervisor ignores a service stop.
        return 0

    monkeypatch.setattr(lite, "run", supervisor)
    assert manager.serve() == 0
    assert manager.state().pid == 0 and not manager.request.exists()
    assert manager.logs(config, False) == 0
    lines = capsys.readouterr().out.splitlines()
    assert len(lines) == 50 and lines[0] == "11" and lines[-1] == "last message"


def test_invalid_windows_service_does_not_launch_a_command(
    manager: windows.WindowsService,
    tmp_path: Path,
) -> None:
    write_private(
        manager.path, json.dumps(["other.exe", "--path", str(tmp_path), "--port", "7777"])
    )
    with pytest.raises(service.ServiceError, match="Cannot read"):
        service._installed(manager)

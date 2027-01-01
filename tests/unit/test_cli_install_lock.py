"""Installer exclusion across processes, clients, profiles and removal aliases."""

from __future__ import annotations

import argparse
import queue
import subprocess
import sys
import threading
from pathlib import Path

import pytest

from server.cli import install
from server.cli.install_lock import InstallLockError, install_lock, receipt_lock_path
from server.cli.install_receipt import load_receipt, receipt_path
from server.cli.uninstall import add_parser

_DRIVER = r"""
import argparse
import sys
from server.cli import install
import server.cli.uninstall as removal
from server.cli.install_lock import install_lock

operation, client, pause, *flags = sys.argv[1:]
def checkpoint():
    print("LOCKED", flush=True)
    if sys.stdin.readline().strip() != "continue":
        raise RuntimeError("missing release signal")

if operation == "hold":
    with install_lock(dry_run=False):
        checkpoint()
    result = 0
else:
    if pause == "yes":
        if operation == "install":
            original = install._perform_install
            def perform(args, **kwargs):
                result = original(args, **kwargs)
                if not args.dry_run:
                    checkpoint()
                return result
            install._perform_install = perform
        else:
            original = removal._save_selected
            def save(*args, **kwargs):
                checkpoint()
                return original(*args, **kwargs)
            removal._save_selected = save
    parser = argparse.ArgumentParser()
    if operation == "install":
        install._add_install_flags(parser)
        args = parser.parse_args([
            "--client", client, "--token", "lock-test-token", "--server-url", "https://loom.test",
            "--no-hook", "--no-record-sessions", *flags,
        ])
        result = install._cmd_install(args)
    else:
        sub = parser.add_subparsers()
        removal.add_parser(sub)
        args = parser.parse_args(["uninstall", "--client", client, *flags])
        result = args.func(args)
print("RESULT=" + str(result), flush=True)
"""


@pytest.fixture
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))
    for key in (
        "CLAUDE_CONFIG_DIR",
        "CODEX_HOME",
        "COPILOT_HOME",
        "OPENCODE_CONFIG_DIR",
        "XDG_CONFIG_HOME",
        "LOOM_CLIENT_ID",
        "LOOM_WORKLOAD_TOKEN",
        "LOOM_WORKLOAD_TOKEN_FILE",
        "LOOM_API_KEY_FILE",
    ):
        monkeypatch.delenv(key, raising=False)
    return home


def _start(operation: str, client: str = "zed", *, pause: bool = False) -> subprocess.Popen[str]:
    return subprocess.Popen(
        [sys.executable, "-c", _DRIVER, operation, client, "yes" if pause else "no"],
        cwd=Path(__file__).resolve().parents[2],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )


def _ready(process: subprocess.Popen[str]) -> None:
    signals: queue.Queue[str] = queue.Queue()

    def read() -> None:
        assert process.stdout is not None
        for line in process.stdout:
            if line.strip() == "LOCKED":
                signals.put("locked")
                return
        signals.put("exited before locking")

    reader = threading.Thread(target=read, daemon=True)
    reader.start()
    assert signals.get(timeout=20) == "locked"
    reader.join(timeout=5)
    assert not reader.is_alive()


def _stop(process: subprocess.Popen[str]) -> None:
    if process.poll() is None:
        process.kill()
    process.communicate(timeout=20)


def _finish(process: subprocess.Popen[str], *, release: bool = False) -> tuple[str, str]:
    out, err = process.communicate("continue\n" if release else None, timeout=20)
    assert process.returncode == 0, out + err
    return out, err


def _run(operation: str, client: str, expected: int = 0) -> None:
    process = _start(operation, client)
    try:
        out, err = _finish(process)
        assert f"RESULT={expected}" in out, out + err
        if expected:
            assert "another installer operation is running" in err
    finally:
        _stop(process)


def _snapshot(home: Path) -> dict[str, bytes]:
    return {str(p.relative_to(home)): p.read_bytes() for p in home.rglob("*") if p.is_file()}


@pytest.mark.parametrize("question", ["hooks", "sessions"])
def test_prompt_allows_another_installer_and_rechecks_ownership(
    home: Path, monkeypatch: pytest.MonkeyPatch, question: str
) -> None:
    monkeypatch.setattr(sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr(install, "_detect_installed_clients", lambda: ["cursor"])
    parser = argparse.ArgumentParser()
    install._add_install_flags(parser)
    flags = ["--no-record-sessions"] if question == "hooks" else ["--client", "codex", "--no-hook"]
    args = parser.parse_args(
        ["--token", "lock-test-token", "--server-url", "https://loom.test", *flags]
    )
    asked = []
    snapshots = []

    def answer(prompt: str) -> str:
        asked.append(prompt)
        # This subprocess must finish while the first operation is waiting for its answer.
        _run("install", "vscode")
        if question == "hooks":
            target = install.resolve_install_path("cursor")
            contents = '{"mcpServers":{"loom":{"command":"mine"}}}'
        else:
            target = home / ".loom/config.json"
            contents = '{"url":"https://mine.test","token":"mine"}'
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(contents)
        snapshots.append(_snapshot(home))
        return "y"

    monkeypatch.setattr("builtins.input", answer)
    assert install._cmd_install(args) == 1
    assert len(asked) == 1
    assert _snapshot(home) == snapshots[0]
    assert set(load_receipt()["installs"]) == {"vscode"}


@pytest.mark.parametrize(
    "first,second",
    [
        ("install", "install"),
        ("install", "uninstall"),
        ("uninstall", "install"),
        ("uninstall", "uninstall"),
    ],
)
def test_overlapping_operations_preserve_ownership_and_retry(
    home: Path, first: str, second: str
) -> None:
    if first == "uninstall":
        _run("install", "zed")
    if second == "uninstall":
        _run("install", "vscode")
    process = _start(first, "zed", pause=True)
    try:
        _ready(process)
        before = _snapshot(home)
        _run(second, "vscode", expected=1)
        assert _snapshot(home) == before
        out, err = _finish(process, release=True)
        assert "RESULT=0" in out, out + err
    finally:
        _stop(process)
    _run(second, "vscode")
    expected = ({"zed"} if first == "install" else set()) | (
        {"vscode"} if second == "install" else set()
    )
    assert set(load_receipt()["installs"]) == expected
    assert (home / ".config/zed/settings.json").exists() == ("zed" in expected)
    assert install.resolve_install_path("vscode").exists() == ("vscode" in expected)
    assert receipt_lock_path().exists()


def _install_args(*flags: str) -> argparse.Namespace:
    parser = argparse.ArgumentParser()
    install._add_install_flags(parser)
    return parser.parse_args(
        [
            "--client",
            "zed",
            "--token",
            "lock-test-token",
            "--server-url",
            "https://loom.test",
            "--no-hook",
            "--no-record-sessions",
            *flags,
        ]
    )


def _remove_args(*flags: str) -> argparse.Namespace:
    parser = argparse.ArgumentParser()
    add_parser(parser.add_subparsers())
    return parser.parse_args(["uninstall", "--client", "zed", *flags])


@pytest.mark.parametrize("operation", ["install", "uninstall", "alias"])
@pytest.mark.parametrize("client", ["codex", "claude-code"])
def test_contention_precedes_receipt_reads_and_mutations_across_profiles(
    home: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    operation: str,
    client: str,
) -> None:
    import server.cli.install_receipt as receipts
    import server.cli.uninstall as removal

    def forbidden(*args, **kwargs):
        pytest.fail("receipt read before acquiring exclusion")

    process = _start("hold")
    try:
        _ready(process)
        path = receipt_lock_path()
        before = _snapshot(home)
        monkeypatch.setenv("CODEX_HOME", str(home / "other-codex"))
        monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(home / "other-claude"))
        assert receipt_lock_path() == path
        monkeypatch.setattr(receipts, "load_receipt", forbidden)
        monkeypatch.setattr(removal, "load_receipt", forbidden)
        if operation == "uninstall":
            args = _remove_args()
            args.client = [client]
            assert args.func(args) == 1
        else:
            args = _install_args(*(["--remove"] if operation == "alias" else []))
            args.client = [client]
            assert install._cmd_install(args) == 1
        assert "another installer operation is running" in capsys.readouterr().err
        assert _snapshot(home) == before
        _finish(process, release=True)
    finally:
        _stop(process)


def test_lock_releases_after_exception_and_alias_does_not_lock_twice(
    home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    original = install._perform_install

    def fail(args, **kwargs):
        if args.dry_run:
            return original(args, **kwargs)
        raise RuntimeError("installation interrupted")

    with monkeypatch.context() as patch:
        patch.setattr(install, "_perform_install", fail)
        with pytest.raises(RuntimeError, match="installation interrupted"):
            install._cmd_install(_install_args())
    assert install._cmd_install(_install_args()) == 0
    path = receipt_lock_path()
    inode = path.stat().st_ino
    assert install._cmd_install(_install_args("--remove")) == 0
    assert not receipt_path().exists()
    assert path.stat().st_ino == inode
    with install_lock(dry_run=False):
        assert path.stat().st_ino == inode


def test_lock_releases_when_holder_is_terminated(home: Path) -> None:
    process = _start("hold")
    try:
        _ready(process)
        path = receipt_lock_path()
        inode = path.stat().st_ino
        process.kill()
        process.communicate(timeout=20)
        with install_lock(dry_run=False):
            assert path.stat().st_ino == inode
    finally:
        _stop(process)


@pytest.mark.parametrize("operation", ["install", "uninstall", "alias"])
@pytest.mark.parametrize("flag", ["--dry-run", "--diff"])
def test_preview_does_not_create_a_lock_or_change_configuration(
    home: Path, operation: str, flag: str
) -> None:
    before = _snapshot(home)
    if operation == "uninstall":
        args = _remove_args(flag)
        assert args.func(args) == 0
    else:
        args = _install_args(flag, *(["--remove"] if operation == "alias" else []))
        assert install._cmd_install(args) == 0
    assert _snapshot(home) == before
    assert not receipt_lock_path().exists()
    assert not (home / ".loom").exists()


def test_persistent_lock_is_private_and_shared_only_by_its_receipt_location(
    home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = receipt_lock_path()
    with install_lock(dry_run=False):
        assert path.parent == receipt_path().parent
        assert path.stat().st_mode & 0o777 == 0o600
        assert path.parent.stat().st_mode & 0o777 == 0o700
        with pytest.raises(InstallLockError, match="another installer operation"):
            with install_lock(dry_run=False):
                pytest.fail("second opener acquired the same lock")
        other = home / "other-home"
        monkeypatch.setenv("HOME", str(other))
        assert receipt_lock_path() != path
        with install_lock(dry_run=False):
            assert receipt_lock_path().exists()
    assert path.exists()


@pytest.mark.parametrize("flag", ["--dry-run", "--diff"])
def test_preview_does_not_alter_or_replace_an_active_lock(home: Path, flag: str) -> None:
    process = _start("hold")
    try:
        _ready(process)
        path = receipt_lock_path()
        inode = path.stat().st_ino
        before = _snapshot(home)
        assert install._cmd_install(_install_args(flag)) == 0
        args = _remove_args(flag)
        assert args.func(args) == 0
        assert _snapshot(home) == before
        assert path.stat().st_ino == inode
        _run("install", "vscode", expected=1)
        _finish(process, release=True)
    finally:
        _stop(process)


@pytest.mark.parametrize("explicit", [False, True])
@pytest.mark.parametrize("changed", ["url", "token"])
def test_prompt_refuses_changed_implicit_connection(
    home: Path, monkeypatch: pytest.MonkeyPatch, explicit: bool, changed: str
) -> None:
    import json

    monkeypatch.delenv("LOOM_BASE_URL", raising=False)
    monkeypatch.delenv("LOOM_API_KEY", raising=False)
    config = home / ".loom/config.json"
    config.parent.mkdir(parents=True)
    saved = {"url": "https://loom.test", "token": "lock-test-token"}
    config.write_text(json.dumps(saved))
    parser = argparse.ArgumentParser()
    install._add_install_flags(parser)
    flags = ["--server-url", saved["url"], "--token", saved["token"]] if explicit else []
    args = parser.parse_args(["--client", "vscode", "--no-hook", "--no-record-sessions", *flags])

    def rotate(*args):
        # A separate process acquires the installer lock while the prompt is open.
        code = """
import json, sys
from pathlib import Path
from server.cli.install_lock import install_lock
with install_lock(dry_run=False):
    path = Path.home() / '.loom/config.json'
    saved = json.loads(path.read_text())
    saved[sys.argv[1]] = sys.argv[2]
    path.write_text(json.dumps(saved))
"""
        value = "https://new.test" if changed == "url" else "new-token"
        subprocess.run([sys.executable, "-c", code, changed, value], check=True, timeout=20)
        saved[changed] = value

    monkeypatch.setattr(install, "_install_decisions", rotate)
    assert install._cmd_install(args) == (0 if explicit else 1)
    assert json.loads(config.read_text()) == saved
    assert install.resolve_install_path("vscode").exists() is explicit

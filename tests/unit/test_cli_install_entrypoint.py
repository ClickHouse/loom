"""The client installer does not load the server's indexing dependencies."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

_CLIENT_ONLY = """
import importlib.abc
import runpy
import sys

entrypoint = sys.argv.pop(1)

class ClientOnly(importlib.abc.MetaPathFinder):
    def find_spec(self, fullname, path=None, target=None):
        if fullname in ('server.core.bm25', 'icu4py'):
            raise AssertionError('server import: ' + fullname)
        return None

sys.meta_path.insert(0, ClientOnly())
if entrypoint == 'module':
    runpy.run_module('server.cli', run_name='__main__')
else:
    from server.cli.app import main
    raise SystemExit(main(sys.argv[1:]))
"""


def _run(entrypoint: str, home: Path, *args: str) -> subprocess.CompletedProcess[str]:
    root = Path(__file__).resolve().parents[2]
    env = {
        "HOME": str(home),
        "USERPROFILE": str(home),
        "PATH": os.defpath,
        "LOOM_ENV_FILE": "",
        "LOOM_SETTINGS_FILE": "",
        "PYTHONPATH": os.pathsep.join([str(root), str(root / "sdk/python")]),
    }
    return subprocess.run(
        [sys.executable, "-P", "-c", _CLIENT_ONLY, entrypoint, "install", *args],
        cwd=home,
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )


@pytest.mark.parametrize("entrypoint", ["app", "module"])
def test_install_help_does_not_load_server_dependencies(entrypoint: str, tmp_path: Path) -> None:
    result = _run(entrypoint, tmp_path, "--help")
    assert result.returncode == 0, result.stderr
    assert "usage: loom install" in result.stdout
    assert "--client" in result.stdout and "--dry-run" in result.stdout


@pytest.mark.parametrize("entrypoint", ["app", "module"])
def test_install_dry_run_does_not_load_server_dependencies(entrypoint: str, tmp_path: Path) -> None:
    result = _run(
        entrypoint,
        tmp_path,
        "--dry-run",
        "--client",
        "vscode",
        "--no-hook",
        "--server-url",
        "http://localhost:7777",
        "--token",
        "sample-token",
    )
    assert result.returncode == 0, result.stderr
    assert "would write to:" in result.stdout and "/mcp" in result.stdout
    assert "sample-token" not in result.stdout + result.stderr
    assert not list(tmp_path.iterdir())

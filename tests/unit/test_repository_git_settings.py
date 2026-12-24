"""Git settings shared by mirror reads, compiler jobs and housekeeping."""

from __future__ import annotations

import asyncio
import os
from pathlib import Path
from typing import Any

import pytest

from server.code.app.index import gitrepo, mirrors
from server.tracker.app import patch_history
from tests.unit.code_fixtures import git_config
from tests.unit.git_repo import git


async def test_mirror_reads_override_local_program_settings(tmp_path: Path) -> None:
    git(tmp_path, "init", "--bare", "-q")
    expected = {
        "core.hooksPath": os.devnull,
        "core.fsmonitor": "false",
        "core.alternateRefsCommand": "true",
        "core.sshCommand": "ssh",
        "log.showSignature": "false",
        "gpg.program": "false",
        "gpg.ssh.program": "false",
        "gpg.x509.program": "false",
    }
    for key in expected:
        git(tmp_path, "config", "--local", key, "true" if key == "log.showSignature" else "local")

    harness = git_config(gitrepo.git_config_env())
    for key, value in expected.items():
        read = ("config", "--get", key)
        assert (await gitrepo.run(str(tmp_path), *read)).strip() == value
        rc, text = await patch_history._git_rc(str(tmp_path), *read, timeout_s=10)
        assert rc == 0 and text.strip() == value
        assert harness[key] == value


@pytest.mark.parametrize("command", ["diff", "log", "show", "blame"])
async def test_history_reads_use_git_output_only(
    command: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[tuple[str, ...]] = []

    async def record(*argv: str, **kwargs: Any) -> None:
        index = argv.index(command)
        if "--literal-pathspecs" in argv:
            assert argv[index - 1] == "--literal-pathspecs"
        calls.append(argv[index + 1 :])
        raise OSError("not started")

    monkeypatch.setattr(asyncio, "create_subprocess_exec", record)
    with pytest.raises(OSError, match="not started"):
        await gitrepo.run("mirror", command, "HEAD")
    with pytest.raises(OSError, match="not started"):
        await gitrepo.run_bounded("mirror", command, "HEAD", max_bytes=32)
    if command == "diff":
        with pytest.raises(OSError, match="not started"):
            await gitrepo.run("mirror", "--literal-pathspecs", command, "HEAD")
    if command == "log":
        with pytest.raises(OSError, match="not started"):
            await gitrepo.edits_of("mirror", "a" * 40, "b" * 40, "file", "pattern")
        with pytest.raises(OSError, match="not started"):
            await patch_history._git_rc("mirror", command, "HEAD", timeout_s=10)
    for args in calls:
        assert "--no-textconv" in args[:-1]
        if command != "blame":
            assert "--no-ext-diff" in args[:-1]


async def test_mirror_maintenance_uses_the_repository_environment(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def record(*argv: str, **kwargs: Any) -> None:
        assert kwargs.get("env") == gitrepo.auth_env()
        raise OSError("not started")

    monkeypatch.setattr(asyncio, "create_subprocess_exec", record)
    with pytest.raises(OSError, match="not started"):
        await mirrors._low_priority_git("mirror", "gc")

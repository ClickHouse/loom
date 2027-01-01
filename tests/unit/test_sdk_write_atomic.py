"""`loom._files.write_atomic`: a file asked for a mode has it from its first byte, past the
umask, and a file asked for none keeps its own mode or takes the umask's."""

from __future__ import annotations

import os
import stat
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from loom._files import write_atomic


def _mode(p: Path) -> int:
    return stat.S_IMODE(p.stat().st_mode)


@pytest.fixture
def umask() -> Iterator[None]:
    old = os.umask(0o022)
    try:
        yield
    finally:
        os.umask(old)


def test_a_private_file_is_private_from_its_first_byte(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, umask: None
) -> None:
    fdopen = os.fdopen
    created: list[int] = []

    def opened(fd: int, *args: Any, **kwargs: Any) -> Any:
        created.append(stat.S_IMODE(os.fstat(fd).st_mode))  # before any byte is written
        return fdopen(fd, *args, **kwargs)

    monkeypatch.setattr(os, "fdopen", opened)
    path = tmp_path / "audit.jsonl"
    write_atomic(path, b"query text\n", mode=0o600)
    assert created == [0o600]
    assert path.read_bytes() == b"query text\n" and _mode(path) == 0o600
    assert [p.name for p in tmp_path.iterdir()] == ["audit.jsonl"]  # no temp left behind


def test_a_mode_is_set_past_the_umask_and_none_keeps_the_files_own(
    tmp_path: Path, umask: None
) -> None:
    os.umask(0o077)
    hook = tmp_path / "hook"
    write_atomic(hook, b"#!/bin/sh\n", 0o755)
    assert _mode(hook) == 0o755
    os.umask(0o022)
    new = tmp_path / "new"
    write_atomic(new, b"a")
    assert _mode(new) == 0o644
    kept = tmp_path / "kept"
    kept.write_bytes(b"old")
    kept.chmod(0o640)
    write_atomic(kept, b"b")
    assert kept.read_bytes() == b"b" and _mode(kept) == 0o640

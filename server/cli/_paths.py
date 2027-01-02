"""How the CLI writes the files that hold credentials or a preview's evidence. The
checkout root the commands read files beside is `server.core.paths.REPO_ROOT`."""

from __future__ import annotations

import os
import tempfile
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path

_WriteObserver = Callable[[Path, bytes | None, tuple[str, str] | None], None]
_write_observer: ContextVar[_WriteObserver | None] = ContextVar("loom_write_observer", default=None)
_write_guard: ContextVar[Callable[[Path], None] | None] = ContextVar(
    "loom_write_guard", default=None
)


@contextmanager
def watch_writes(observer: _WriteObserver, guard: Callable[[Path], None]) -> Iterator[None]:
    """Report each file `write_private` or a journal helper writes or deletes."""
    token = _write_observer.set(observer)
    guard_token = _write_guard.set(guard)
    try:
        yield
    finally:
        _write_guard.reset(guard_token)
        _write_observer.reset(token)


def check_write(path: Path) -> None:
    guard = _write_guard.get()
    if guard is not None:
        guard(path)


def observed_write(
    path: Path, data: bytes | None, *, registration: tuple[str, str] | None = None
) -> None:
    observer = _write_observer.get()
    if observer is not None:
        observer(path, data, registration)


def deleted_path(path: Path) -> None:
    """Report a file deleted while a write watcher is active."""
    observed_write(path, None)


def write_private(path: Path, text: str, *, newline: str | None = None) -> Path:
    """Replace `path` with `text`, owner-only (0600) from the first byte.

    A temp file beside `path` (mkstemp creates it 0600) is renamed over it, so
    a reader never sees a partial file and a crash leaves the old one. A
    missing parent is created 0700. For every file that holds a token or a
    secret: the token file, client MCP configs, `.env`. `newline` is passed
    to the text stream: None translates each ``\\n`` to the platform
    separator, and ``""`` writes the characters in `text` unchanged.
    """
    if not path.parent.exists():
        path.parent.mkdir(parents=True, mode=0o700)
    fd, tmp = tempfile.mkstemp(prefix=path.name + ".", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline=newline) as fh:
            fh.write(text)
        data = Path(tmp).read_bytes() if _write_observer.get() is not None else None
        check_write(path)
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise
    if data is not None:
        observed_write(path, data)
    return path


def create_private(path: Path, text: str) -> Path:
    """Create `path` holding `text`, owner-only (0600), and never over an existing file:
    `FileExistsError` when one is there, a symlink included. For a file that must stay
    the one its writer saw, such as a preview whose evidence expires. A write that fails
    removes the file this call created, so the name holds the whole text or nothing."""
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
    except BaseException:
        path.unlink(missing_ok=True)
        raise
    return path

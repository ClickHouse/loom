"""How the CLI writes the files that hold credentials or a preview's evidence. The
checkout root the commands read files beside is `server.core.paths.REPO_ROOT`."""

from __future__ import annotations

import os
import tempfile
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path

_WriteObserver = Callable[[Path, bytes | None], None]
_write_observer: ContextVar[_WriteObserver | None] = ContextVar("loom_write_observer", default=None)


@contextmanager
def watch_writes(observer: _WriteObserver) -> Iterator[None]:
    """Report each file `write_private` or a journal helper writes or deletes."""
    token = _write_observer.set(observer)
    try:
        yield
    finally:
        _write_observer.reset(token)


def _observed(path: Path, data: bytes | None) -> None:
    observer = _write_observer.get()
    if observer is not None:
        observer(path, data)


def written_path(path: Path) -> None:
    """Report a file an external tool wrote while a write watcher is active."""
    if _write_observer.get() is None:
        return
    try:
        data = path.read_bytes() if path.exists() else None
    except OSError:
        return
    _observed(path, data)


def deleted_path(path: Path) -> None:
    """Report a file deleted while a write watcher is active."""
    _observed(path, None)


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
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise
    if _write_observer.get() is not None:
        try:
            data = path.read_bytes()
        except OSError:
            data = None
        _observed(path, data)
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

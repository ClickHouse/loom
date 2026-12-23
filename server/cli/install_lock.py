"""Serialize local installer mutations across clients and profiles."""

from __future__ import annotations

import os
import stat
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from server.cli.install_receipt import receipt_path
from server.core.file_lock import lock_exclusive


class InstallLockError(Exception):
    """Another installer is active, or its lock cannot safely be acquired."""


def receipt_lock_path() -> Path:
    receipt = receipt_path()
    return receipt.parent.resolve() / (receipt.name + ".lock")


def _open_lock(path: Path) -> int:
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    descriptor = os.open(path, os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0), 0o600)
    try:
        info = os.fstat(descriptor)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise OSError("installer lock must be a regular file with one link")
        if os.name != "nt" and (info.st_uid != os.geteuid() or stat.S_IMODE(info.st_mode) != 0o600):
            raise OSError("installer lock must be owned by this user with mode 0600")
        lock_exclusive(descriptor)
        return descriptor
    except BaseException:
        os.close(descriptor)
        raise


@contextmanager
def install_lock(*, dry_run: bool) -> Iterator[None]:
    if dry_run:
        yield
        return
    path = receipt_lock_path()
    try:
        descriptor = _open_lock(path)
    except BlockingIOError as exc:
        raise InstallLockError(
            f"another loom install or uninstall is running ({path}); retry after it finishes"
        ) from exc
    except OSError as exc:
        raise InstallLockError(f"could not acquire installer lock {path} ({exc})") from exc
    try:
        yield
    finally:
        # Keep the file: unlinking it would let another opener lock a different inode.
        os.close(descriptor)

"""The lock files beside a bare mirror: whole-file `flock(2)`s that keep the
processes of one host apart (`.clone-lock` for a clone, `.fetch-lock` for every
fetch, `.gc-lock` for gc). The kernel drops a lock when the last process sharing it
exits, and a fetch or gc job outside the bwrap sandbox inherits its caller's, so one
that outlived its worker keeps it. Also the name of a clone's temp tree,
`<mirror>.partial-<pid>-<ns>`.

With both the fetch and the gc lock held, no fetch or gc the server runs on this host writes
the mirror; a `loom code backfill` or `reconcile` fetch takes no fetch lock, and its command
ends it at the fetch timeout. So a git lock file there older than that timeout is one a
stopped fetch or gc left, and a fetch removes it (`fetching`). It removes the same way a
`.keep` that git's fetch wrote beside the pack it received, once that old; the next gc then
merges that pack. The fetch tries the gc lock without waiting, so only one of the two is
ever waited for."""

from __future__ import annotations

import asyncio
import contextlib
import os
import re
import time
from collections.abc import AsyncIterator
from contextvars import ContextVar
from pathlib import Path

from server.code.app.index.git_locks import remove_stale
from server.code.app.index.repo_modes import lock_file_mode, open_lock_file, prepare_lock_file
from server.core.file_lock import lock_exclusive
from server.settings import settings

# A clone's temp tree beside its mirror: `<mirror>.partial-<pid>-<monotonic ns>`.
_PARTIAL = re.compile(r"\A(.+)\.partial-\d+-\d+")  # fullmatch only
# The mirror whose fetch lock the running block holds, and what its fetches inherit.
_fetching: ContextVar[tuple[str, tuple[int, ...]] | None] = ContextVar(
    "loom_mirror_fetching", default=None
)


def partial_temp_dir(git_dir: str) -> str:
    """A new temp tree name for a clone of `git_dir`."""
    return f"{git_dir}.partial-{os.getpid()}-{time.monotonic_ns()}"


def partial_mirror(path: str) -> str | None:
    """The mirror a clone's temp tree belongs to; None for any other path."""
    m = _PARTIAL.fullmatch(os.path.basename(path))
    return os.path.join(os.path.dirname(path), m.group(1)) if m else None


def try_lock(path: str) -> int | None:
    """An fd holding an exclusive lock on `path`, None when another process holds it."""
    try:
        fd = open_lock_file(path, lock_file_mode(path))
    except OSError:
        return None
    try:
        lock_exclusive(fd)
    except OSError:
        os.close(fd)
        return None
    return fd


async def lock_file(path: str) -> int:
    """An fd holding an exclusive lock on `path`, polled for, so a cancelled
    wait holds nothing."""
    mode = await asyncio.to_thread(prepare_lock_file, path)
    # On the loop, as entry_lock opens its own: an open in a thread a cancellation
    # abandons would leak its fd.
    fd = open_lock_file(path, mode)
    try:
        while True:
            try:
                lock_exclusive(fd)
                return fd
            except BlockingIOError:
                await asyncio.sleep(0.5)
    except BaseException:
        os.close(fd)
        raise


def fetch_lock_path(git_dir: str) -> str:
    return f"{git_dir}.fetch-lock"


def gc_lock_path(git_dir: str) -> str:
    return f"{git_dir}.gc-lock"


@contextlib.asynccontextmanager
async def fetch_lock(git_dir: str) -> AsyncIterator[None]:
    """Held by every fetch into the mirror (the pass, the host loop, a read's fetch,
    a clone's pins), so two processes of the host never update its refs at once."""
    fd = await lock_file(fetch_lock_path(git_dir))
    try:
        async with fetching(git_dir, fd):
            yield
    finally:
        os.close(fd)


@contextlib.asynccontextmanager
async def fetching(git_dir: str, fd: int) -> AsyncIterator[None]:
    """The block of a caller that holds `git_dir`'s fetch lock on `fd`: the stale git
    locks in the mirror go first (`_remove_stale_locks`), and each fetch into the mirror
    inside inherits `fd` (`fetch_fds`)."""
    await _remove_stale_locks(git_dir)
    token = _fetching.set((git_dir, hold_fds(fd)))
    try:
        yield
    finally:
        _fetching.reset(token)


def fetch_fds(git_dir: str) -> tuple[int, ...]:
    """The descriptors a fetch into `git_dir` inherits: the fetch lock of the running
    `fetching` block, () outside one or for another mirror."""
    held = _fetching.get()
    if held is None or os.path.abspath(held[0]) != os.path.abspath(git_dir):
        return ()
    return held[1]


def hold_fds(fd: int) -> tuple[int, ...]:
    """The descriptors a job holding the lock on `fd` inherits: none on Windows, where a
    child inherits no descriptor by number."""
    return () if os.name == "nt" else (fd,)


async def _remove_stale_locks(git_dir: str) -> None:
    """With the mirror's gc lock also taken, without waiting, remove each git lock file, and
    each `.keep` a stopped fetch left, in `git_dir` at least `code_git_fetch_timeout_s` old
    (`git_locks.remove_stale`). The caller holds the fetch lock. While a gc runs nothing is
    removed, nor on Windows, which has no directory descriptors to walk by."""
    if os.name == "nt":
        return
    # On the loop, as lock_file opens: a try in a thread a cancellation abandons would leak
    # its fd, and with it the gc lock, until the process exits.
    fd = try_lock(gc_lock_path(git_dir))
    if fd is None:
        return
    try:
        bound = float(settings.code_git_fetch_timeout_s)
        await asyncio.to_thread(remove_stale, Path(git_dir), bound, who="mirror fetch")
    finally:
        os.close(fd)

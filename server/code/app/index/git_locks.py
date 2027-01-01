"""A compiler tier's checkout worked in by one process at a time, and the git lock files
a stopped git left there removed.

Git writes a file by creating `<file>.lock` beside it and renaming it into place. A git
killed in between leaves the lock, and every later git that needs the file fails with
"File exists". Git never removes another process's lock, so without this the tier
fails every pass until someone deletes it.

A pass holds `<checkout>/.git/loom-tier-lock` (`CHECKOUT_LOCK`), a whole-file flock, from
the moment the tier accepted the checkout (`take`) to its end (`holding`), and hands it to
each git job it starts there (`before_git`, `JobOptions.hold_fds`). So nothing is written
into a checkout the tier refuses (a `.git` another repository shares, a tree the tier did
not create), and a checkout another process holds is a skip before the pass records a start
or moves the tree. The kernel keeps a flock until the last process sharing it exits, across
containers, so while a pass holds the lock no git Loom started runs in the checkout, a job
that outlived its worker included (a git step's job ends shortly after its own timeout,
`sandbox.JobOptions`; a checkout gc runs until it finishes). A lock file there that is also
older than the timeout of Loom's git steps is one a stopped git left: a shell's or an
agent's git does not live that long. `remove_stale` removes those, and leaves a younger
one, whose step then fails as before."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import stat
import time
from collections.abc import AsyncIterator, Iterator
from contextvars import ContextVar
from dataclasses import dataclass
from pathlib import Path

from server.code.app.index.entry_lock import check_held
from server.code.app.index.repo_modes import lock_file_mode, open_lock_file
from server.core.file_lock import lock_exclusive

logger = logging.getLogger("loom.code_index.git_locks")

CHECKOUT_LOCK = "loom-tier-lock"  # in <checkout>/.git/
# The lock files git takes at the top of a git directory. config.lock is the submodule
# steps': `git submodule sync` rewrites .git/config. gc.pid.lock is a gc's: while it is
# there no later gc starts.
_TOP_LOCKS = (
    "index.lock",
    "HEAD.lock",
    "shallow.lock",
    "packed-refs.lock",
    "config.lock",
    "gc.pid.lock",
)
# Every `*.lock` under these too: a ref's, and a reflog's, which a checkout's gc takes first
# when it expires them (a mirror keeps no reflogs).
_LOCK_TREES = ("refs", "logs")
# The commit-graph's, which a gc killed while it writes the graph leaves: every later gc
# then exits 128 on it.
_GRAPH_LOCKS = (
    ("objects/info", "commit-graph.lock"),
    ("objects/info/commit-graphs", "commit-graph-chain.lock"),
)


class CheckoutHeld(Exception):
    """Another process, or another pass of this one, holds the checkout's lock."""

    def __init__(self, checkout: str) -> None:
        super().__init__(f"checkout {checkout} held")
        self.path = checkout


@dataclass
class _Hold:
    checkout: str  # real path
    who: str
    fd: int | None = None
    # Whether a take found `.git` there: until then the next one tries again.
    settled: bool = False


_hold: ContextVar[_Hold | None] = ContextVar("loom_checkout_hold", default=None)


@contextlib.asynccontextmanager
async def holding(checkout: Path | str, who: str, *, at_once: bool = False) -> AsyncIterator[None]:
    """Hold `checkout`'s lock from the block's first `take` or `before_git` to its end, or
    with `at_once` from its start (a wrapper that runs no git step itself), when `.git` is a
    real directory then. `CheckoutHeld` when another process, or another block of this one,
    holds it. `who` names the holder in the log."""
    hold = _start(checkout, who, at_once=at_once)
    token = _hold.set(hold)
    try:
        yield
    finally:
        _hold.reset(token)
        if hold.fd is not None:
            os.close(hold.fd)


def _start(checkout: Path | str, who: str, *, at_once: bool) -> _Hold:
    # A sync helper because ruff's ASYNC240 refuses os.path calls in an async body; the
    # realpath and the take are cheap enough to run on the loop.
    hold = _Hold(os.path.realpath(checkout), who)
    if at_once:
        _take(hold)
    return hold


def _take(hold: _Hold) -> None:
    """Take the lock into `hold` once `.git` is there. A lock that cannot be opened or
    locked for another reason than a holder (a link at its path, no permission) is
    logged: the pass then runs without it, as before, and removes nothing."""
    if os.name == "nt":
        return  # no O_NOFOLLOW or dir_fd; the tiers' harnesses are bash scripts
    git_dir = os.path.join(hold.checkout, ".git")
    try:
        folder = os.open(git_dir, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    except FileNotFoundError:
        return  # a missing or empty checkout: nothing to hold yet
    except OSError:
        hold.settled = True  # a link or a file: the tier refuses such a checkout
        return
    hold.settled = True
    try:
        mode = lock_file_mode(os.path.join(git_dir, CHECKOUT_LOCK))
        fd = open_lock_file(CHECKOUT_LOCK, mode, dir_fd=folder)
    except OSError as e:
        _not_taken(hold, e)
        return
    finally:
        os.close(folder)
    try:
        lock_exclusive(fd)
    except BlockingIOError:
        os.close(fd)
        raise CheckoutHeld(hold.checkout) from None
    except OSError as e:
        os.close(fd)
        _not_taken(hold, e)
        return
    hold.fd = fd


def _not_taken(hold: _Hold, error: OSError) -> None:
    logger.warning(
        "%s: checkout lock %s not taken (%s); no git lock is removed there",
        hold.who,
        os.path.join(hold.checkout, ".git", CHECKOUT_LOCK),
        error,
    )


def take(checkout: Path | str) -> None:
    """Take the running pass's lock of `checkout` now, the tier having accepted the tree
    (`compiler_tier._prepare_checkout`), unless the pass took it already. Nothing when the
    pass is not `holding` `checkout`; `CheckoutHeld` when another holds it."""
    _held(checkout)


async def before_git(checkout: Path | str, bound_s: float) -> tuple[int, ...]:
    """What a git job in `checkout` holds: the running pass's checkout lock, taken now
    when the pass has not yet, once the git locks there at least `bound_s` old are
    removed (`remove_stale`). () when the running pass is not `holding` `checkout`, or
    could not take its lock. `CheckoutHeld` when another holds it."""
    hold = _held(checkout)
    if hold is None or hold.fd is None:
        return ()
    await asyncio.to_thread(remove_stale, Path(hold.checkout, ".git"), bound_s, who=hold.who)
    return (hold.fd,)


def _held(checkout: Path | str) -> _Hold | None:
    """The running pass's hold when it is of `checkout`, its lock taken now when the pass
    has not yet; None when the pass is not `holding` `checkout`."""
    hold = _hold.get()
    if hold is None or os.path.realpath(checkout) != hold.checkout:
        return None
    if not hold.settled:
        _take(hold)
    return hold


def remove_stale(git_dir: Path, bound_s: float, *, who: str) -> None:
    """Remove each git lock file in `git_dir` whose mtime is at least `bound_s` ago:
    `_TOP_LOCKS` at its top, `_GRAPH_LOCKS`, every `*.lock` under its refs/ and logs/, and
    the same in each submodule store under its modules/ (as `submodule_stores` finds them).
    Only regular files are removed, by name relative to a directory opened without following
    a link, so nothing outside `git_dir` is read or removed. One the unlink refuses is
    logged and stays, and the git step fails on it as before.

    The caller holds what keeps Loom's git out of `git_dir` meanwhile: a checkout's lock
    (`holding`), or both of a mirror's fetch and gc locks (`mirror_locks.fetching`).
    `check_held()` before each removal keeps a pass that lost its entry's lease from
    removing any. Between the stat and the unlink only a git Loom did not start could
    replace the file: that window is accepted."""
    try:
        top = os.open(git_dir, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    except OSError:
        return
    try:
        _remove_in(top, str(git_dir), bound_s, who)
        for path, dirs, files, fd in _walk(top, "modules"):
            if "HEAD" in files and "objects" in dirs:
                _remove_in(fd, os.path.join(git_dir, path), bound_s, who)
                dirs[:] = ["modules"] if "modules" in dirs else []
    finally:
        os.close(top)


def _walk(folder: int, name: str) -> Iterator[tuple[str, list[str], list[str], int]]:
    """os.fwalk of `name` in the directory `folder`, never through a link: nothing when
    it is missing or not a real directory."""
    with contextlib.suppress(OSError):
        yield from os.fwalk(name, dir_fd=folder, follow_symlinks=False)


def _remove_in(git_fd: int, git_dir: str, bound_s: float, who: str) -> None:
    """`remove_stale` of one repository's own locks: its top ones, the commit-graph's and
    those under refs/ and logs/."""
    for name in _TOP_LOCKS:
        _remove_if_stale(git_fd, name, git_dir, bound_s, who)
    for folder, name in _GRAPH_LOCKS:
        fd = _open_dir(git_fd, folder)
        if fd is not None:
            try:
                _remove_if_stale(fd, name, os.path.join(git_dir, folder), bound_s, who)
            finally:
                os.close(fd)
    for tree in _LOCK_TREES:
        for path, _, files, fd in _walk(git_fd, tree):
            for name in files:
                if name.endswith(".lock"):
                    _remove_if_stale(fd, name, os.path.join(git_dir, path), bound_s, who)


def _open_dir(folder: int, path: str) -> int | None:
    """The directory `path` in the directory `folder`, each part opened without following
    a link; None when one is missing or not a real directory."""
    fd = folder
    for part in path.split("/"):
        try:
            child = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
        except OSError:
            return None
        finally:
            if fd != folder:  # a parent this loop opened
                os.close(fd)
        fd = child
    return fd


def _remove_if_stale(folder: int, name: str, where: str, bound_s: float, who: str) -> None:
    try:
        st = os.stat(name, dir_fd=folder, follow_symlinks=False)
    except OSError:
        return
    age = time.time() - st.st_mtime  # a future mtime is young
    if not stat.S_ISREG(st.st_mode) or age < bound_s:
        return
    check_held()
    try:
        os.unlink(name, dir_fd=folder)
    except FileNotFoundError:
        return
    except OSError as e:  # a read-only mount or no write access
        logger.warning("%s: git lock %s not removed: %s", who, os.path.join(where, name), e)
        return
    logger.warning(
        "%s: removed git lock %s (%.0f s old, past the %.0f s bound of a git step); no git "
        "Loom started on this host runs there",
        who,
        os.path.join(where, name),
        age,
        bound_s,
    )

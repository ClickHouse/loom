"""A repository added by its path on the server's disk.

On a single-user server that only this machine reaches, the one user names a path to
`code.repo.add` and `code.repo.remote_branches`, under a directory
LOOM_CODE_LOCAL_ROOTS lists. `admit` says whether a path is one Loom reads and names its
entry; `path_entry_skip` is the rule every later clone and fetch of that entry asks.

What confines a read is the mount, not these checks: a job that reads an entry added by
path mounts the listed directory that holds it read-only, or does not start
(`gitrepo.remote_access`), so whatever the path has become by the time the job starts,
the job reads nothing outside the listed directory but what every repository job mounts
(the host's system paths, the server's Python, the toolchains on its PATH). The checks
give the caller the reason before a job is spent. Under a listed directory they follow
no link, in the path or at a place a job hides, so where a link leads decides no
answer. Of the disk outside the listed directories they resolve the server's home and
Loom's own directories and nothing else (`gitrepo.mount_fault`).
"""

from __future__ import annotations

import errno
import os
import stat
from typing import Any

from server.auth.single_user import reachable_only_locally
from server.code.app.index import sandbox
from server.code.app.index.gitrepo import (
    PATH_NOT_MOUNTED,
    descend,
    is_path_entry,
    listed_root,
    local_path,
    mount_fault,
    mounted_root,
)
from server.code.domain.index.remote import path_repo_name, storable_path
from server.settings import settings

# What `path_entry_skip` answers. Each is a fixed sentence that holds no path: a skip
# reason reaches pass notes, which other principals read once sign-in is on.
SANDBOX_SKIP = "repository added by path, no clone or fetch without the sandbox"
SINGLE_USER_SKIP = (
    "repository added by path, no clone or fetch unless the server is single-user and "
    "only this machine reaches it"
)
# The reasons the rule gives, for a caller that tells them from another skip.
PATH_ENTRY_SKIPS = (SANDBOX_SKIP, SINGLE_USER_SKIP, PATH_NOT_MOUNTED)
# What `code.repo.add_branch` answers a caller that is not the one user, on a
# single-user server only this machine reaches.
NOT_THE_USER = (
    "repository added by path, a branch of it is added only by a call without a token "
    "over HTTP from this machine"
)

# What each fault of a listed directory's mount says (`gitrepo.mount_fault`): `where` is
# the listed directory, or for `link` and `hidden` the place under it that every job
# hides. Every fault has a sentence, so `admit` walks only under a directory a job mounts.
_NO_MOUNT = {
    "missing": (
        "{where}, which LOOM_CODE_LOCAL_ROOTS lists, is not there or is no directory, so "
        "no repository job mounts it"
    ),
    "home": (
        "{where} is the server's home directory or a directory above it, which no "
        "repository job mounts; replace it in LOOM_CODE_LOCAL_ROOTS with a directory below it"
    ),
    "system": (
        "{where} is a system path, which no repository job mounts as a repository's "
        "directory; list another directory in LOOM_CODE_LOCAL_ROOTS"
    ),
    "data": (
        "{where} is inside Loom's data directory, which no path is added from; list "
        "another directory in LOOM_CODE_LOCAL_ROOTS"
    ),
    "unreadable": (
        "{where}, which LOOM_CODE_LOCAL_ROOTS lists, cannot be resolved or looked at by "
        "the server, so no repository job mounts it"
    ),
    "link": (
        "{where}, a place repository jobs hide, is a symlink or passes through one, so no "
        "repository job mounts the directory LOOM_CODE_LOCAL_ROOTS lists above it; remove "
        "the link or list another directory"
    ),
    "hidden": "{path} is under {where}, which repository jobs cannot read",
}
# What each error of the walk says of the path, shown as the caller wrote it. An error's
# own text names a path, which no answer shows; any other error gives its kind alone.
_UNREAD = {
    errno.ELOOP: (
        "{path} is or passes through a symlink, which is not followed; write the path it leads to"
    ),
    errno.ENOENT: "{path} does not exist",
    errno.ENOTDIR: "{path} is not a directory",
    errno.EACCES: (
        "{path} cannot be checked: the server has no permission to look at it or at a "
        "directory above it"
    ),
}
_UNREAD_OTHER = "{path} cannot be read by the server ({kind})"
# The most of a `.git` file that is read: a worktree's holds one short line.
_GIT_FILE_BYTES = 4096
_WORKTREES = "/.git/worktrees/"


def not_listed() -> str:
    """The one sentence for every path that is not, as written, a listed directory or
    under one, whether it is there or not: nothing is read to give it. It shows the
    list as the server holds it, each directory with its own links resolved at load,
    since a path is taken only where it is written under one of them."""
    listed = ", ".join(settings.code_local_root_dirs()) or "no directory"
    return (
        "the path is not under a directory LOOM_CODE_LOCAL_ROOTS lists; it is compared "
        "as written, with no symlink followed, against the list as the server resolved "
        f"it: {listed}"
    )


def admit(path: str) -> tuple[str, str]:
    """(the entry's name, the path it stores) for the absolute path `path` when Loom
    reads the repository there, else ValueError with the reason. `path` is one
    `server_path` gives. The stored path is `path` as written, with a repeated or
    trailing `/` dropped: what a job mounts under and git is given. It reads the disk:
    call it in a thread.

    No link under a listed directory is followed, and nothing outside the listed
    directories is looked at but the server's home and Loom's own directories
    (`gitrepo.mount_fault`). In order: `path` holds nothing a stored path may not and
    no `.` or `..` segment, and is a listed directory or under one as text
    (`not_listed` otherwise, with nothing read); a job mounts that directory and shows
    the path under it (`gitrepo.mount_fault`); each part of the path below the
    directory is a directory and no link, opened inside the one before it
    (`gitrepo.descend`); the directory reached holds a repository of its own
    (`_git_refusal`). That last look goes through the directory's descriptor, so the
    answer describes the directory that was walked, whatever stands at the path by
    then."""
    plain = path.startswith("/") and storable_path(path) and not {".", ".."} & set(path.split("/"))
    stored = os.path.normpath(path) if plain else ""
    root = listed_root(stored)
    if not root:
        raise ValueError(not_listed())
    why, where = mount_fault(stored, root)
    refusal = _NO_MOUNT[why].format(path=path, where=where) if why else ""
    if not refusal:
        try:
            fd = descend(root, [part for part in stored[len(root) :].split("/") if part])
            try:
                refusal = _git_refusal(path, stored, fd)
            finally:
                os.close(fd)
        except OSError as e:
            refusal = _UNREAD.get(e.errno or 0, _UNREAD_OTHER).format(
                path=path, kind=type(e).__name__
            )
    if refusal:
        raise ValueError(refusal)
    return path_repo_name(stored), stored


def _mode(name: str, fd: int) -> int:
    """The mode of `name` in the directory open at `fd`, a link not followed, 0 where
    no such name is. A name the server may not look at is no missing one: that error is
    raised."""
    try:
        return os.stat(name, dir_fd=fd, follow_symlinks=False).st_mode
    except FileNotFoundError:
        return 0


def _git_refusal(path: str, stored: str, fd: int) -> str:
    """Why the directory open at `fd` holds no repository of its own, '' when it does: a
    `.git` directory, or with no `.git` a bare repository (a `HEAD` file and an
    `objects` directory). A `.git` that is a file keeps the git directory elsewhere,
    which a job that mounts the listed directory may not see: a linked worktree is told
    its main repository, any other is refused. A `.git` that is a link is not
    followed."""
    mode = _mode(".git", fd)
    if not mode:
        bare = stat.S_ISREG(_mode("HEAD", fd)) and stat.S_ISDIR(_mode("objects", fd))
        return "" if bare else f"{path} is not a git repository"
    if stat.S_ISDIR(mode):
        return ""
    if stat.S_ISLNK(mode):
        return f"{path}/.git is a link, which is not followed; add the repository it points to"
    if not stat.S_ISREG(mode):
        return f"{path} is not a git repository"
    return _git_file_refusal(path, stored, fd)


def _git_file_refusal(path: str, stored: str, fd: int) -> str:
    """The refusal of the directory open at `fd` whose `.git` is a file. The file is
    opened without following a link and without waiting on a pipe put in its place,
    checked to be a regular file, and at most `_GIT_FILE_BYTES` of it are read. A
    `gitdir:` line that names a directory under some `.git/worktrees/` is a linked
    worktree's: the sentence names the main repository, the text before it made absolute
    against the worktree. A line with a control character names no path the sentence
    shows."""
    elsewhere = (
        f"{path} keeps its git directory elsewhere (its .git is a file), which is not "
        "read; add the repository that holds it"
    )
    try:
        file = os.open(".git", os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=fd)
    except PermissionError:
        raise
    except OSError as e:
        if e.errno == errno.ELOOP:
            return f"{path}/.git is a link, which is not followed; add the repository it points to"
        return f"{path} is not a git repository"
    try:
        if not stat.S_ISREG(os.fstat(file).st_mode):
            return f"{path} is not a git repository"
        text = os.read(file, _GIT_FILE_BYTES).decode("utf-8", "replace")
    except OSError:
        return f"{path} is not a git repository"
    finally:
        os.close(file)
    line = text.split("\n", 1)[0].strip()
    if not line.startswith("gitdir:") or _WORKTREES not in line or not storable_path(line):
        return elsewhere
    main = line.removeprefix("gitdir:").strip().partition(_WORKTREES)[0]
    main = os.path.normpath(os.path.join(stored, main))
    return f"{path} is a linked worktree; add its main repository {main} instead"


def path_entry_skip(cfg: Any) -> str:
    """Why no job may clone or fetch `cfg` now, '' when one may and for every entry that
    is not added by path. An entry added by path is read only inside the sandbox, only
    on a single-user server that only this machine reaches, and only while a job mounts
    a listed directory above its stored path and shows the path under it
    (`gitrepo.mounted_root`): with sign-in turned on, with the server opened to another
    machine, with the directory taken off the list, with a listed directory no job
    mounts above the path or with the path in a place every job hides, its clone and
    every fetch stop. There a job would mount the path itself, as it does for an
    operator's entry, and nothing would confine the read once the path is swapped for a
    link. A job asks again when it starts and does not start where the answer changed
    (`gitrepo.remote_access`). The entry's path is compared as text and never read. The
    listed directory, the server's home and Loom's own directories are resolved and
    looked at, and under the listed directory the places every job hides are walked,
    through no link (`gitrepo.mount_fault`); a listed directory the server cannot
    resolve or look at is one no job mounts. Resolving a directory looks at each part
    of its path, and each hidden place is opened part by part below the listed
    directory, so the cost grows with their depth. It is spent where the caller runs:
    `compiler_tier.unsandboxed_skip` asks on the worker's event loop, for each such
    entry at each pass, so a listed directory on a filesystem that hangs holds that
    loop for as long. The settings and the launch environment decide the rest, so a
    `loom code` process answers as the server does."""
    if not is_path_entry(cfg):
        return ""
    return path_entry_reason(cfg, sandboxed=sandbox.sandbox_available())


def path_entry_reason(cfg: Any, *, sandboxed: bool) -> str:
    """`path_entry_skip`'s rule for a host where the sandbox does (`sandboxed`) or does not
    run, without a probe. It looks at the disk (`gitrepo.mounted_root`)."""
    if not is_path_entry(cfg):
        return ""
    if not sandboxed:
        return SANDBOX_SKIP
    if not single_user_only():
        return SINGLE_USER_SKIP
    if not mounted_root(local_path(cfg.git_remote)):
        return PATH_NOT_MOUNTED
    return ""


def single_user_only() -> bool:
    """Whether the server is single-user and only this machine reaches it. The settings
    and the launch environment say: nothing is read from the disk."""
    return settings.effective_identity_provider() == "single-user" and reachable_only_locally()


__all__ = [
    "NOT_THE_USER",
    "PATH_ENTRY_SKIPS",
    "SANDBOX_SKIP",
    "SINGLE_USER_SKIP",
    "admit",
    "not_listed",
    "path_entry_reason",
    "path_entry_skip",
    "single_user_only",
]

"""Which directories hold what an entry works in: its mirror, its checkouts and each link
on the way there. Every job that removes, cleans or force-checks-out a directory Loom
derives or finds by its name asks here first."""

from __future__ import annotations

import logging
import os
import shutil
from collections.abc import Iterable
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING

from server.code.domain.index.compiler_tiers import TIER_PRODUCERS

if TYPE_CHECKING:
    from server.code.domain.index.repos import EntryDirs, RepoConfig

logger = logging.getLogger("loom.code_index.entry_paths")

# Why a tier takes no tree `holds_entry_path` is true of, after the tree's name.
HOLDS_ENTRY_PATH = (
    "holds the checkout or the mirror of an entry; give each a directory outside the others"
)
# Why no tree is taken or removed while no entry's directories are known.
UNREAD = "LOOM_CODE_REPOS_JSON is not a JSON array, so it may be a directory of an entry"


@dataclass(frozen=True, slots=True)
class Held:
    """Directories as resolved names and as inodes: a second spelling of one directory (a
    case-insensitive filesystem, a bind mount) has the same inode."""

    names: set[str]
    inodes: set[tuple[int, int]]
    unread: bool = False  # the operator's entries are not known: anything may be held

    def __contains__(self, path: object) -> bool:
        real = os.path.realpath(str(path))
        return real in self.names or _inode(real) in self.inodes

    def has_place(self, path: str | os.PathLike[str]) -> bool:
        """As `in`, for the last name of `path` itself and not for what a link there names."""
        parent, name = os.path.split(physical(path))
        place = os.path.join(os.path.realpath(parent), name)
        return place in self.names or _inode(place) in self.inodes


def held(paths: Iterable[str], *, inside: bool = False) -> Held:
    """The directories that go with `paths`: where each leads, the links on the way and
    every directory above one of those. With `inside`, only the directories above."""
    return _held({w for p in paths if is_a_path(p) for w in links_of(p)}, inside=inside)


def _held(ways: Iterable[str], *, inside: bool) -> Held:
    found = Held(set(), set())
    for way in ways:
        here = os.path.dirname(way) if inside else way
        while here not in found.names:
            found.names.add(here)
            if inode := _inode(here):
                found.inodes.add(inode)
            here = os.path.dirname(here)
    return found


def entry_paths(cfgs: Iterable[RepoConfig]) -> set[str]:
    """The mirror, the checkout each entry configures and the one of each tier it may run."""
    from server.code.app.index.producer_inference import runnable_producers
    from server.code.domain.index.repos import checkout_for, entry_checkout

    return {
        path
        for c in cfgs
        for path in (
            c.git_dir,
            entry_checkout(c),
            *(checkout_for(c, p) for p in runnable_producers(c)),
        )
    }


def kept_dirs(cfgs: Iterable[RepoConfig], unlisted: EntryDirs | None) -> Held:
    """`held` for `cfgs` and for the entries `configured_repos` leaves out (`unlisted_dirs`),
    each checkout with the ones of the tiers beside it."""
    from server.code.domain.index.repos import sibling_checkout

    mirrors, checkouts = unlisted or (set[str](), set[str]())
    beside = {sibling_checkout(c, p) for c in checkouts for p in TIER_PRODUCERS}
    found = held(entry_paths(cfgs) | mirrors | checkouts | beside)
    return replace(found, unread=unlisted is None)


def configured_paths() -> Held:
    """`kept_dirs` of every entry: what no job may remove for its name alone."""
    from server.code.domain.index.repos import configured_repos, unlisted_dirs

    return kept_dirs(configured_repos(), unlisted_dirs())


def holds_entry_path(
    cfg: RepoConfig, tree: str | os.PathLike[str], *, untracked: str | None = None
) -> bool:
    """Whether a checkout or a mirror of an entry, `cfg` included, or a link on the way to
    one lies inside `tree`: a forced checkout or a clean of `tree` could overwrite or remove
    it. A tier's sibling checkout lies beside its entry's, so that one stands for both. The
    tree's own `.git`, which neither git command touches, may be a mirror. `untracked` is for a
    tree that is not cleaned: a directory in it that no commit tracks, or ''. A forced checkout
    writes nothing there, and a path that leads back to `tree` loses nothing to one."""
    from server.code.domain.index.repos import configured_repos, entry_checkout, unlisted_dirs

    paths = {p for c in (cfg, *configured_repos()) for p in (c.git_dir, entry_checkout(c))}
    paths = {p for p in paths.union(*(unlisted_dirs() or ())) if is_a_path(p)}
    if untracked is not None:
        paths = {p for p in paths if os.path.realpath(p) != os.path.realpath(tree)}
    git = os.path.join(os.path.realpath(tree), ".git")
    at = _inode(git)  # by its own place: a link to it elsewhere in the tree counts
    ways = {w for p in paths for w in links_of(p)}
    ways = {w for w in ways if w != git and (at is None or _inode(w) != at)}
    if untracked:
        ways = {w for w in ways if not f"{w}{os.sep}".startswith(f"{untracked}{os.sep}")}
    return tree in _held(ways, inside=True)


def _inode(path: str) -> tuple[int, int] | None:
    try:
        st = os.lstat(path)
    except OSError:
        return None
    return st.st_dev, st.st_ino


def is_a_path(path: str) -> bool:
    """Whether a directory can have this name: not '', no NUL and no lone surrogate."""
    try:
        return bool(path) and b"\0" not in os.fsencode(path)
    except ValueError:
        return False


def physical(path: str | os.PathLike[str]) -> str:
    """The one absolute path a job judges, locks, lists, mounts and removes for a configured
    `path`. Git and the kernel follow a link before the `..` after it, where `abspath`, a
    mount and a shell's `cd` fold the two as text: what comes before the last `..` is
    resolved, the rest kept as written, so a link there is still seen. '' stays '', and a
    path whose `..` leads nowhere keeps it, so it never names the directory beside it."""
    if not path:
        return ""
    way, rest = _last_up(path)
    if not way:
        return os.path.abspath(path)
    if not os.path.isdir(way):
        return os.path.join(os.getcwd(), path)
    return os.path.abspath(os.path.join(os.path.realpath(way), *rest))


def _last_up(path: str | os.PathLike[str]) -> tuple[str, list[str]]:
    """The absolute `path` up to its last `..`, '' without one, and the names after that."""
    parts = os.path.join(os.getcwd(), path).split(os.sep)
    up = len(parts) - parts[::-1].index(os.pardir) if os.pardir in parts else 0
    return os.sep.join(parts[:up]), parts[up:]


def no_directory(path: str | os.PathLike[str]) -> str:
    """Why `path` can be no directory of Loom's to work in or to remove, '' when it can. One
    that is not there yet can, unless the kernel cannot follow a `..` on the way, be it in
    `path` or in the target of a link (`_walk`)."""
    if not path:
        return "it is not set"
    if not is_a_path(os.fspath(path)):
        return "no directory can have this name"
    real, _, astray = _walk(os.fspath(path))
    if astray:
        return "its `..` leads nowhere"
    return "" if real.strip(os.sep) else "it is the filesystem root"


def keeps(path: str | os.PathLike[str], kept: Held | None = None) -> str:
    """Why no job may remove what is at `path`, '' when one may. `kept` is `configured_paths`
    unless the caller judges by other entries. A link is judged by its own place: removed,
    it takes nothing from what it leads to."""
    kept = kept or configured_paths()
    if kept.unread:
        return UNREAD
    if os.path.islink(path):
        found = kept.has_place(path)
    elif why := no_directory(path):
        return why
    else:
        found = path in kept
    return f"it {HOLDS_ENTRY_PATH}" if found else ""


def remove_dir(path: str, kept: Held | None = None) -> bool:
    """Remove a directory Loom found by its name, unless something `keeps` it."""
    if why := keeps(path, kept):
        logger.warning("%s not removed: %s", path, why)
        return False
    shutil.rmtree(path, ignore_errors=True)
    return True


def links_of(path: str) -> set[str]:
    """Where `path` leads, each link it goes through and each directory it goes up from by
    `..`, with their parents resolved: it leads nowhere without one of them."""
    real, links, _ = _walk(path)
    return {real, *links}


def _walk(path: str) -> tuple[str, set[str], bool]:
    """(where `path` leads, what `links_of` adds to it, whether it leads nowhere because a
    `..` in it or in a link's target goes up from what is no directory). As in the kernel
    40 links are the limit; the next one of a loop counts as a plain name."""
    parts = os.path.join(os.getcwd(), path).split(os.sep)
    real, links, left, astray = os.sep, set[str](), 40, False
    while parts:
        part = parts.pop(0)
        if part == os.pardir:
            links.add(real)
            astray = astray or not os.path.isdir(real)
        here = os.path.normpath(os.path.join(real, part))
        if left and os.path.islink(here):
            links.add(here)
            left -= 1
            target = os.readlink(here)
            real = os.sep if os.path.isabs(target) else real
            parts = target.split(os.sep) + parts
        else:
            real = here
    return real, links, astray

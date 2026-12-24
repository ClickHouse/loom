"""Which directories hold what an entry works in: its mirror, its checkouts and each link
on the way there. Every job that removes, cleans or force-checks-out a directory Loom
derives or finds by its name asks here first."""

from __future__ import annotations

import os
from collections.abc import Iterable
from dataclasses import dataclass
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from server.code.domain.index.repos import RepoConfig

# Why a tier takes no tree `holds_entry_path` is true of, after the tree's name.
HOLDS_ENTRY_PATH = (
    "holds the checkout or the mirror of an entry; give each a directory outside the others"
)


@dataclass(frozen=True, slots=True)
class Held:
    """Directories as resolved names and as inodes: a second spelling of one directory (a
    case-insensitive filesystem, a bind mount) has the same inode."""

    names: set[str]
    inodes: set[tuple[int, int]]

    def __contains__(self, path: object) -> bool:
        real = os.path.realpath(str(path))
        return real in self.names or _inode(real) in self.inodes


def held(paths: Iterable[str], *, inside: bool = False) -> Held:
    """The directories that go with `paths`: where each leads, the links on the way and
    every directory above one of those. With `inside`, only the directories above."""
    return _held({w for p in paths if p for w in links_of(p)}, inside=inside)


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


def configured_paths() -> Held:
    """`held` for every configured entry: what no job may remove for its name alone."""
    from server.code.domain.index.repos import configured_repos

    return held(entry_paths(configured_repos()))


def holds_entry_path(cfg: RepoConfig, tree: str | os.PathLike[str], *, untracked: str = "") -> bool:
    """Whether a checkout or a mirror of an entry, `cfg` included, or a link on the way to
    one lies inside `tree`: a forced checkout or a clean of `tree` could overwrite or remove
    it. A tier's sibling checkout lies beside its entry's, so that one stands for both. The
    tree's own `.git`, which neither git command touches, may be a mirror. `untracked` is a
    directory in it that no commit of the tree tracks: a forced checkout writes nothing there."""
    from server.code.domain.index.repos import configured_repos, entry_checkout

    paths = {p for c in (cfg, *configured_repos()) for p in (c.git_dir, entry_checkout(c))}
    git = os.path.join(os.path.realpath(tree), ".git")
    at = _inode(git)  # by its own place: a link to it elsewhere in the tree counts
    ways = {w for p in paths if p for w in links_of(p)}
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


def physical(path: str | os.PathLike[str]) -> str:
    """The one absolute path a job judges, locks, lists, mounts and removes for a configured
    `path`. Git and the kernel follow a link before the `..` after it, where `abspath`, a
    mount and a shell's `cd` fold the two as text: what comes before the last `..` is
    resolved, the rest kept as written, so a link there is still seen. '' stays ''."""
    if not path:
        return ""
    parts = os.path.join(os.getcwd(), path).split(os.sep)
    if os.pardir not in parts:
        return os.path.abspath(path)
    up = len(parts) - parts[::-1].index(os.pardir)
    return os.path.abspath(os.path.join(os.path.realpath(os.sep.join(parts[:up])), *parts[up:]))


def links_of(path: str) -> set[str]:
    """Where `path` leads, each link it goes through and each directory it goes up from by
    `..`, with their parents resolved: it leads nowhere without one of them. As in the
    kernel 40 links are the limit; the next one of a loop counts as a plain name."""
    parts = os.path.join(os.getcwd(), path).split(os.sep)
    real, links, left = os.sep, set(), 40
    while parts:
        part = parts.pop(0)
        if part == os.pardir:
            links.add(real)
        here = os.path.normpath(os.path.join(real, part))
        if left and os.path.islink(here):
            links.add(here)
            left -= 1
            target = os.readlink(here)
            real = os.sep if os.path.isabs(target) else real
            parts = target.split(os.sep) + parts
        else:
            real = here
    return {real, *links}

"""Which directories hold what an entry works in: its mirror, its checkouts and each link
on the way there. Every job that removes, cleans or force-checks-out a directory Loom
derives or finds by its name asks here first."""

from __future__ import annotations

import os
from collections.abc import Iterable
from dataclasses import dataclass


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
    found = Held(set(), set())
    for way in {w for p in paths if p for w in links_of(p)}:
        here = os.path.dirname(way) if inside else way
        while here not in found.names:
            found.names.add(here)
            if inode := _inode(here):
                found.inodes.add(inode)
            here = os.path.dirname(here)
    return found


def _inode(path: str) -> tuple[int, int] | None:
    try:
        st = os.lstat(path)
    except OSError:
        return None
    return st.st_dev, st.st_ino


def links_of(path: str) -> set[str]:
    """Where `path` leads and each link it goes through, with their parents resolved. As in
    the kernel 40 links are the limit; the next one of a loop counts as a plain name."""
    parts = os.path.join(os.getcwd(), path).split(os.sep)
    real, links, left = os.sep, set(), 40
    while parts:
        here = os.path.normpath(os.path.join(real, parts.pop(0)))
        if left and os.path.islink(here):
            links.add(here)
            left -= 1
            target = os.readlink(here)
            real = os.sep if os.path.isabs(target) else real
            parts = target.split(os.sep) + parts
        else:
            real = here
    return {real, *links}

"""A line of a file at an older commit, placed in the file at a later one, from the hunks
of a `git diff -U0` between the two."""

from __future__ import annotations

import re
from typing import NamedTuple

# `@@ -old_start[,old_len] +new_start[,new_len] @@`; a missing length is 1
HUNK_HEADER = r"@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@"
_HUNK = re.compile("^" + HUNK_HEADER, re.MULTILINE)


class Hunk(NamedTuple):
    old_start: int
    old_len: int
    new_start: int
    new_len: int


class Placed(NamedTuple):
    line: int  # the line in the later file
    changed: bool  # the later commit rewrote or removed the line


def hunks(diff: str) -> list[Hunk]:
    """The hunk headers of a one-file `-U0` diff, in order."""
    return [
        Hunk(int(a), int(b) if b else 1, int(c), int(d) if d else 1)
        for a, b, c, d in _HUNK.findall(diff)
    ]


def placed(hunks_of_file: list[Hunk], line: int) -> Placed:
    """Where `line` of the older file is in the later one. A line no hunk touches moves by
    the lines the hunks above it add and remove. A line a hunk rewrites lands on the line
    of the hunk's new side at the same offset, or on its last line; a line a hunk removes
    lands on the line kept before the removal (line 1 for a removal at the top), which
    the later file holds also when the removal was at its end, unless it emptied the
    file."""
    shift = 0
    for h in hunks_of_file:  # git lists a file's hunks in order
        if h.old_len == 0:  # lines added after old line `old_start`
            if line > h.old_start:
                shift += h.new_len
            continue
        if line < h.old_start:
            break
        if line < h.old_start + h.old_len:
            if h.new_len == 0:  # removed: the header names the new line before the cut
                return Placed(max(h.new_start, 1), True)
            return Placed(h.new_start + min(line - h.old_start, h.new_len - 1), True)
        shift += h.new_len - h.old_len
    return Placed(line + shift, False)

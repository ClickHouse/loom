"""Placing lines of an older file in a later one from the hunks between them."""

from __future__ import annotations

import random

from server.code.domain.lines_since import Hunk, HunkIndex, Placed


def _walked(hunks: list[Hunk], line: int) -> Placed:
    """`HunkIndex.placed` the slow way: walk every hunk above the line."""
    shift = 0
    for h in hunks:
        if h.old_len == 0:
            if line > h.old_start:
                shift += h.new_len
            continue
        if line < h.old_start:
            break
        if line < h.old_start + h.old_len:
            if h.new_len == 0:
                return Placed(max(h.new_start, 1), True)
            return Placed(h.new_start + min(line - h.old_start, h.new_len - 1), True)
        shift += h.new_len - h.old_len
    return Placed(line + shift, False)


def _random_hunks(rng: random.Random, count: int) -> tuple[list[Hunk], int]:
    """`count` hunks in git's order, none overlapping, and a line past the last."""
    hunks, line = [], rng.randint(0, 3)
    for _ in range(count):
        old_len = rng.choice([0, 0, 1, 2, 3])
        hunks.append(Hunk(line, old_len, line + rng.randint(-5, 5), rng.randint(0, 4)))
        line += old_len + rng.randint(1, 4)
    return hunks, line


def test_the_index_places_each_line_as_a_walk_of_the_hunks_does() -> None:
    """`HunkIndex.placed` lands every line where walking the hunks above it does, around
    insertions, removals and rewrites, and `line` agrees for each line no hunk changed."""
    rng = random.Random(7)
    for _ in range(200):
        hunks, end = _random_hunks(rng, rng.randint(0, 8))
        index = HunkIndex(hunks)
        for old in range(1, end + 3):
            p = _walked(hunks, old)
            assert index.placed(old) == p, (hunks, old)
            if not p.changed:
                assert index.line(old) == p.line, (hunks, old)


class _Visited(list):
    """A list of hunks that counts the hunks its reads hand out."""

    visited = 0

    def __getitem__(self, key):
        got = super().__getitem__(key)
        self.visited += len(got) if isinstance(key, slice) else 1
        return got

    def __iter__(self):
        # a list's own iterator reads its items without calling __getitem__
        for item in super().__iter__():
            self.visited += 1
            yield item


def test_each_line_is_placed_by_at_most_two_hunks() -> None:
    """A diff can name thousands of lines of a file the head changed in thousands of
    places: each line looks at the two hunks a binary search finds around it, not at
    every hunk above it (about 12 million steps here, seconds on the event loop)."""
    rng = random.Random(3)
    hunks, end = _random_hunks(rng, 5000)
    lines = rng.sample(range(1, end), 5000)
    index = HunkIndex(hunks)
    index.hunks = visited = _Visited(hunks)
    placed = [index.placed(line) for line in lines]
    assert len(lines) <= visited.visited <= 2 * len(lines)
    assert placed[:50] == [_walked(hunks, line) for line in lines[:50]]


def test_a_hunk_is_placed_unless_the_later_change_reaches_into_it() -> None:
    """A later insertion just above a hunk moves it and one just after its last line leaves
    it in place; one between two of its lines, a rewrite of one of them (a context line
    too), for a hunk of no old lines a change to the line after its insertion point, or,
    beside lines the hunk adds before its first old line or after its last, an insertion or
    a change to the line there, leaves it unplaced. A removal above moves it up."""

    def moved(hunks: list[Hunk], start: int, count: int, **edges: bool) -> int | None:
        return HunkIndex(hunks).moved_start(start, count, **edges)

    assert moved([Hunk(9, 0, 10, 2)], 10, 3) == 12
    assert moved([Hunk(12, 0, 13, 2)], 10, 3) == 10
    assert moved([Hunk(11, 0, 12, 2)], 10, 3) is None
    assert moved([Hunk(12, 1, 12, 1)], 10, 3) is None
    assert moved([Hunk(2, 3, 2, 0)], 10, 3) == 7
    assert moved([Hunk(11, 1, 11, 1)], 10, 0) is None
    assert moved([Hunk(10, 0, 11, 1)], 10, 0) is None
    assert moved([Hunk(12, 1, 12, 1)], 10, 0) == 10
    # lines the hunk adds before its first old line or after its last are between it and the
    # line on that side
    assert moved([Hunk(0, 0, 1, 5)], 1, 3) == 6
    assert moved([Hunk(0, 0, 1, 5)], 1, 3, before=True) is None
    assert moved([Hunk(9, 0, 10, 2)], 10, 3, before=True) is None
    assert moved([Hunk(9, 1, 9, 1)], 10, 3, before=True) is None
    assert moved([Hunk(8, 0, 9, 2)], 10, 3, before=True) == 12
    assert moved([Hunk(12, 0, 13, 2)], 10, 3, after=True) is None
    assert moved([Hunk(13, 1, 13, 1)], 10, 3, after=True) is None
    assert moved([Hunk(13, 0, 14, 2)], 10, 3, after=True) == 10
    assert moved([Hunk(0, 0, 1, 5)], 1, 0) == 6
    # a hunk starting above the hunk reaches into it; ones above that only move it
    assert moved([Hunk(2, 3, 2, 0), Hunk(9, 2, 6, 2)], 10, 3) is None
    assert moved([Hunk(2, 3, 2, 0), Hunk(5, 0, 3, 4), Hunk(20, 1, 21, 1)], 10, 3) == 11

"""Placing lines of an older file in a later one from the hunks between them."""

from __future__ import annotations

import random

from server.code.domain.lines_since import Hunk, HunkIndex, placed


def test_the_index_moves_each_line_no_hunk_changed_as_placed_does() -> None:
    """`HunkIndex.line` moves each line no hunk changed by the same lines as `placed`,
    around insertions, removals and rewrites."""
    rng = random.Random(7)
    for _ in range(200):
        hunks, line = [], rng.randint(0, 3)
        for _ in range(rng.randint(0, 8)):
            old_len = rng.choice([0, 0, 1, 2, 3])
            hunks.append(Hunk(line, old_len, line + rng.randint(-5, 5), rng.randint(0, 4)))
            line += old_len + rng.randint(1, 4)
        index = HunkIndex(hunks)
        for old in range(1, line + 3):
            p = placed(hunks, old)
            if not p.changed:
                assert index.line(old) == p.line, (hunks, old)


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

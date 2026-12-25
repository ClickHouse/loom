"""Request-local path hints. They never cause a lookup or exclude a result."""

from __future__ import annotations

from server.code.domain.units import CodeUnit


class PathFocus:
    def __init__(self, paths: list[str]) -> None:
        self.files = set(paths)
        self.parents = {path.rpartition("/")[0] for path in paths if "/" in path}

    def priority(self, path: str) -> int:
        if path in self.files:
            return 0
        return 1 if path.rpartition("/")[0] in self.parents else 2

    def near_ties(self, units: list[CodeUnit]) -> tuple[list[CodeUnit], int]:
        """A unit may move by one slot, across a positive score gap under 5%."""
        ordered = list(units)
        swaps = 0
        i = 0
        while i + 1 < len(ordered):
            left, right = ordered[i : i + 2]
            if (
                left.score > 0
                and 0.95 * left.score < right.score <= left.score
                and self.priority(right.path) < self.priority(left.path)
            ):
                ordered[i], ordered[i + 1] = right, left
                swaps += 1
                i += 1
            i += 1
        return ordered, swaps

"""Request-local tie breakers. Neither can exclude a result."""

from __future__ import annotations

from server.code.domain.units import CodeUnit


def covered_fraction(unit: CodeUnit, intervals: set[tuple[int, int]]) -> float:
    """Fraction of the unit's inclusive lines covered at least once."""
    if unit.start_line < 1 or unit.end_line < unit.start_line:
        return 0.0
    cursor, covered = unit.start_line, 0
    for start, end in sorted(intervals):
        covered += max(0, min(unit.end_line, end) - max(cursor, start) + 1)
        cursor = max(cursor, end + 1)
    return covered / (unit.end_line - unit.start_line + 1)


class PathFocus:
    def __init__(self, paths: list[str]) -> None:
        self.files = set(paths)
        self.parents = {path.rpartition("/")[0] for path in paths if "/" in path}

    def priority(self, path: str) -> int:
        if path in self.files:
            return 0
        return 1 if path.rpartition("/")[0] in self.parents else 2

    @staticmethod
    def _close(left: CodeUnit, right: CodeUnit) -> bool:
        return left.score > 0 and 0.95 * left.score < right.score <= left.score

    def _can_discount(self, left: CodeUnit, right: CodeUnit) -> bool:
        return (
            self.priority(left.path) == self.priority(right.path)
            and 1 <= left.start_line <= left.end_line
            and 1 <= right.start_line <= right.end_line
        )

    def can_discount(self, units: list[CodeUnit], paths: set[str]) -> bool:
        """Avoid a metadata read if no adjacent pair can move on line coverage."""
        return any(
            left.path in paths and self._close(left, right) and self._can_discount(left, right)
            for left, right in zip(units, units[1:], strict=False)
        )

    def near_ties(
        self, units: list[CodeUnit], overlap: list[float] | None = None
    ) -> tuple[list[CodeUnit], int, int]:
        """One adjacent move across a gap under 5%. Prefer active files first,
        then discount covered lines within a priority. Preserve reported scores."""
        ordered = list(units)
        focus_swaps = overlap_swaps = 0
        i = 0
        while i + 1 < len(ordered):
            left, right = ordered[i : i + 2]
            if self._close(left, right):
                priority = self.priority(left.path) - self.priority(right.path)
                if priority > 0:
                    focus_swaps += 1
                elif (
                    overlap
                    and self._can_discount(left, right)
                    and left.score * (1 - 0.05 * overlap[i])
                    < right.score * (1 - 0.05 * overlap[i + 1])
                ):
                    overlap_swaps += 1
                else:
                    i += 1
                    continue
                ordered[i], ordered[i + 1] = right, left
                i += 1
            i += 1
        return ordered, focus_swaps, overlap_swaps

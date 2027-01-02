"""Serve the decision and its supporting code within a single reply."""

from __future__ import annotations

from collections.abc import Iterator, Mapping
from typing import NamedTuple

from server.code.domain.symbol_body import retained_source_lines
from server.code.domain.units import CodeUnit, budget_units, estimate_unit_tokens


class CompactLines(frozenset[int]):
    """Numbered statements with no literal spanning two source lines."""

    @staticmethod
    def compact(line: str) -> str:
        # Keep nesting visible. One space per four is enough in a preview.
        spaces = len(line) - len(line.lstrip(" "))
        return line[spaces - (spaces + 3) // 4 :]


class FieldWindow(NamedTuple):
    """Consecutive fields and the function verified to read them."""

    start: int
    end: int
    reader: str


class BuilderWindow(NamedTuple):
    """Keep the initializer unless the rest of the group cannot fit."""

    setup: int
    result: int
    end: int


class WorkerWindow(NamedTuple):
    """An early exit beyond the initial alternatives can use spare space."""

    initial: tuple[int, int] | CompactLines
    through_exit: tuple[int, int] | CompactLines


type _Range = tuple[int, int] | FieldWindow | frozenset[int]
type ResultWindow = _Range | BuilderWindow | WorkerWindow


def _ranges(windows: Mapping[str, ResultWindow]) -> Iterator[tuple[str, _Range]]:
    shorter: dict[str, _Range] = {}
    for key, window in windows.items():
        if isinstance(window, BuilderWindow):
            yield key, (window.setup, window.end)
            shorter[key] = window.result, window.end
        elif isinstance(window, WorkerWindow):
            yield key, window.initial
        else:
            yield key, window
    yield from shorter.items()


def _excerpt(unit: CodeUnit, window: _Range) -> CodeUnit | None:
    lines = retained_source_lines(
        dict(
            start_line=unit.start_line,
            end_line=unit.end_line,
            content=unit.body,
            kind="" if isinstance(window, FieldWindow) else unit.kind,
        )
    )
    if not lines:
        return None
    if isinstance(window, frozenset):
        if not window or min(window) < unit.start_line or max(window) > unit.end_line:
            return None
        # Nonadjacent statements must not look like consecutive source.
        if isinstance(window, CompactLines):
            lines = [window.compact(line) for line in lines]
        body = "".join(f"{n}\t{lines[n - unit.start_line]}" for n in sorted(window))
        return unit.model_copy(
            update={
                "body": body,
                "granularity": "preview",
                "next": f"code.symbol name={unit.symbol}",
            }
        )
    start, end = window[:2]
    if not unit.start_line <= start <= end <= unit.end_line:
        return None
    return unit.model_copy(
        update={
            "body": "".join(lines[start - unit.start_line : end - unit.start_line + 1]),
            "start_line": start,
            "end_line": end,
            "granularity": "window",
            "signature": "",
            "description": "",
        }
    )


def field_group(page: list[CodeUnit], windows: Mapping[str, ResultWindow]) -> bool:
    """The factory, its fields and their reader make a useful page on their own."""
    return (
        len(page) == 3
        and page[0].unit_id in windows
        and any(
            isinstance(window := windows.get(page[i].unit_id), FieldWindow)
            and window.reader == page[j].unit_id
            for i, j in ((1, 2), (2, 1))
        )
    )


def fit_result_windows(
    page: list[CodeUnit],
    windows: Mapping[str, ResultWindow],
    group: tuple[int, ...],
    budget: int,
) -> tuple[list[CodeUnit], int] | None:
    """Try the supplied ranges in order, keeping later bodies whole whenever they fit."""
    positions = {u.unit_id: i for i, u in enumerate(page)}
    # An option declaration can sit beyond the page containing its reader.
    # A complete field group can also precede the iterator.
    fields = field_group(page, windows)
    windows = {
        key: window
        for key, window in windows.items()
        if key in positions or not (fields or isinstance(window, FieldWindow))
    }
    if not windows.keys() <= positions.keys():
        return None
    trial = page.copy()
    required = (*group, *(positions[key] for key in windows))
    for key, window in _ranges(windows):
        i = positions[key]
        if not (excerpt := _excerpt(page[i], window)):
            return None
        # Numbering a few short statements can cost more than the whole body.
        if isinstance(window, frozenset) and estimate_unit_tokens(excerpt) >= estimate_unit_tokens(
            page[i]
        ):
            continue
        trial[i] = excerpt
        units, used = budget_units(trial, budget, body_group=required)
        if len(units) == len(page) and all(units[j].body and not units[j].elided for j in required):
            return units, used
    return None

"""Resolve one Python function or method from adjacent ranked source pieces."""

from __future__ import annotations

import ast

from server.code.app.search.preview_delegation import MAX_BODY_CHARS
from server.code.app.search.priors import _source_mention
from server.code.domain.anchor import bare_name
from server.code.domain.extract.chunker import continuation_prefixes
from server.code.domain.extract.lang_python import module_scope
from server.code.domain.extract.py_layouts import is_vendored
from server.code.domain.symbol_body import python_function, retained_source_lines
from server.code.domain.units import CodeUnit

_MAX_PIECES = 4  # not a setting: keep the same definition limit as the search window


def production_source(unit: CodeUnit, *, methods: bool = False) -> bool:
    return (
        unit.path.endswith(".py")
        and unit.symbol.partition("::")[0] == module_scope(unit.path)
        and (methods or unit.symbol.partition("::")[2].isidentifier())
        and _source_mention(unit.path)
        and not is_vendored(unit.path)
    )


def source_lines(u: CodeUnit) -> list[str]:
    if (
        u.elided
        or u.namespace
        or u.granularity != "unit"
        or u.start_line < 1
        or len(u.body) > MAX_BODY_CHARS
    ):
        return []
    row = dict(content=u.body, start_line=u.start_line, end_line=u.end_line, kind=u.kind)
    return retained_source_lines(row) or []


def adjacent_source(unit: CodeUnit, duplicates: list[CodeUnit]) -> str | None:
    """Join ranked pieces only across an exact continuation of the same declaration."""
    parts = [u for u in duplicates if u.symbol == unit.symbol and u.path == unit.path]
    if len(parts) >= _MAX_PIECES:
        return None
    lines: list[str] = []
    end = 0
    for piece in sorted([unit, *parts], key=lambda u: u.start_line):
        if piece.kind != "function" or not (source := source_lines(piece)):
            return None
        if lines:
            marker, _, body = piece.body.partition("\n")
            headers = (prefix + lines[0].strip()[:160] for prefix in continuation_prefixes())
            if (
                piece.start_line != end + 1
                or not lines[-1].endswith("\n")
                or marker not in headers
                or body != "".join(source)
            ):
                return None
        elif piece.body.startswith(continuation_prefixes()):
            return None
        lines.extend(source)
        end = piece.end_line
    return "".join(lines)


def plain_function(unit: CodeUnit, duplicates: list[CodeUnit]) -> ast.FunctionDef | None:
    if not (source := adjacent_source(unit, duplicates)):
        return None
    name = bare_name(unit.symbol)
    fn = python_function(source)
    if not isinstance(fn, ast.FunctionDef) or fn.name != name:
        return None
    method = unit.symbol.count("::") == 2
    return None if fn.decorator_list or bool(fn.col_offset) != method else fn

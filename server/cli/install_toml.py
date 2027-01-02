"""TOML table removal that preserves text outside the managed table."""

from __future__ import annotations

import difflib
import json
import re
import tomllib
from collections.abc import Sequence
from datetime import date, time
from typing import Any

# Mask strings and comments so a header inside a multiline string is never an edit.
_STRINGS = re.compile(
    r'\#[^\n]*|"""(?:\\.|[^\\])*?"""|\x27\x27\x27.*?\x27\x27\x27|"(?:\\.|[^"\\\n])*"|\x27[^\x27\n]*\x27',
    re.DOTALL,
)


def _parts(header: str) -> tuple[str, ...]:
    value: Any = tomllib.loads(header)
    parts = []
    while isinstance(value, dict) and len(value) == 1:
        key, value = next(iter(value.items()))
        parts.append(key)
    return tuple(parts)


def _table_lines(
    text: str, target: tuple[str, ...], *, include_children: bool
) -> tuple[list[str], set[int]]:
    masked = _STRINGS.sub(lambda m: re.sub(r"[^\n]", " ", m.group()), text)
    lines = text.splitlines(keepends=True)
    starts = []
    depth = 0
    for index, line in enumerate(masked.splitlines()):
        if depth == 0 and line.lstrip().startswith("["):
            starts.append((index, _parts(lines[index])))
        depth += line.count("[") - line.count("]")
    removed: set[int] = set()
    for position, (start, name) in enumerate(starts):
        if name != target and not (include_children and name[: len(target)] == target):
            continue
        end = starts[position + 1][0] if position + 1 < len(starts) else len(lines)
        while end > start + 1 and (
            not lines[end - 1].strip() or lines[end - 1].lstrip().startswith("#")
        ):
            end -= 1
        removed.update(range(start, end))
    return lines, removed


def remove_toml_table(
    text: str, table: str | Sequence[str], *, include_children: bool = False
) -> str:
    """Remove the named table, keeping unrelated tables, comments and formatting."""
    target = _parts(f"[{table}]") if isinstance(table, str) else tuple(table)
    lines, removed = _table_lines(text, target, include_children=include_children)
    return "".join(line for index, line in enumerate(lines) if index not in removed)


def _table_value(text: str, table: Sequence[str]) -> Any:
    return _value_at(tomllib.loads(text), table)


def _value_at(value: Any, table: Sequence[str]) -> Any:
    for key in table:
        value = value.get(key) if isinstance(value, dict) else None
    return value


def _toml_value(value: Any) -> str:
    if isinstance(value, dict):
        fields = ", ".join(f"{_toml_value(key)} = {_toml_value(v)}" for key, v in value.items())
        return "{" + fields + "}"
    if isinstance(value, list):
        return "[" + ", ".join(map(_toml_value, value)) + "]"
    if isinstance(value, (date, time)):
        return value.isoformat()
    if isinstance(value, float):
        return repr(value)
    return json.dumps(value, ensure_ascii=False).replace("\x7f", r"\u007f")


def _assignment_end(lines: list[str], start: int, equal: int) -> int | None:
    """The last line of the value starting after `equal` on `start`, when it parses."""
    rhs = lines[start][equal + 1 :]
    for end in range(start, len(lines)):
        if end > start:
            rhs += lines[end]
        try:
            tomllib.loads("value =" + rhs)
        except tomllib.TOMLDecodeError:
            continue
        return end
    return None


def _dotted_assignments(
    text: str, lines: list[str], table: tuple[str, ...]
) -> list[tuple[int, int, int, tuple[str, ...], tuple[str, ...]]]:
    """Locate assignments to the table from a parent, including the document root."""
    masked = _STRINGS.sub(lambda match: re.sub(r"[^\n]", " ", match.group()), text)
    scope: tuple[str, ...] | None = ()
    assignments = []
    depth = 0
    for index, line in enumerate(masked.split("\n")):
        if depth == 0 and line.lstrip().startswith("["):
            scope = None if line.lstrip().startswith("[[") else _parts(lines[index])
        elif depth == 0 and scope is not None and len(scope) < len(table) and "=" in line:
            equal = line.index("=")
            key = scope + _parts(lines[index][:equal] + "= true")
            if key[: len(table)] == table:
                end = _assignment_end(lines, index, equal)
                if end is not None:
                    assignments.append((index, end, equal, scope, key))
        depth += line.count("[") + line.count("{") - line.count("]") - line.count("}")
    return assignments


def restore_dotted_toml_table(before: str, fresh: str, table: tuple[str, ...]) -> str | None:
    """Restore dotted assignments in place and verify the other TOML values."""
    lines = re.split(r"(?<=\n)", fresh)
    assignments = _dotted_assignments(fresh, lines, table)
    if not assignments:
        return None
    expected = tomllib.loads(fresh)
    parent = _value_at(expected, table[:-1])
    old = _table_value(before, table)
    if old is None:
        del parent[table[-1]]
    else:
        parent[table[-1]] = old
    for start, end, equal, _, key in reversed(assignments):
        desired = _value_at(expected, key)
        rhs = lines[start][equal + 1 :]
        for line in lines[start + 1 : end + 1]:
            rhs += line
        try:
            current = tomllib.loads("value =" + rhs)["value"]
        except tomllib.TOMLDecodeError:
            return None
        if desired is None:
            lines[start : end + 1] = [""] * (end - start + 1)
        elif desired != current:
            comment = next(
                (
                    match.start()
                    for match in _STRINGS.finditer(rhs)
                    if match.group().startswith("#")
                ),
                len(rhs),
            )
            leading = len(rhs) - len(rhs.lstrip(" \t"))
            trailing = len(rhs[:comment].rstrip(" \t\r\n"))
            lines[start : end + 1] = [
                lines[start][: equal + 1] + rhs[:leading] + _toml_value(desired) + rhs[trailing:]
            ]
    updated = "".join(lines)
    actual = tomllib.loads(updated)
    if old is None and not parent and len(table) > 1:
        parent_scope = _value_at(expected, table[:-2])
        if _value_at(actual, table[:-1]) is None:
            del parent_scope[table[-2]]
    if actual == expected:
        return updated
    # The CLI can drop keys or move fields between dotted assignments and headers.
    # Restore the whole managed table from the first dotted assignment's scope.
    lines, removed = _table_lines(fresh, table, include_children=True)
    for start, end, _, _, _ in assignments:
        removed.update(range(start, end + 1))
    start, _, _, scope, _ = assignments[0]
    prefix = ".".join(map(_toml_value, table[len(scope) :]))
    replacement = "".join(
        f"{prefix}.{_toml_value(key)} = {_toml_value(value)}\n"
        for key, value in (old or {}).items()
    )
    updated = "".join(
        replacement if index == start else line
        for index, line in enumerate(lines)
        if index == start or index not in removed
    )
    return updated if tomllib.loads(updated) == expected else None


def restore_toml_table(text: str, fresh: str | None, table: Sequence[str]) -> str:
    """Append the named table and its children to a document without them."""
    lines, selected = _table_lines(text, tuple(table), include_children=True)
    section = "".join(line for index, line in enumerate(lines) if index in selected)
    value = _table_value(text, table)
    if not isinstance(value, dict):
        raise ValueError("target is not a TOML table")
    if _table_value(section, table) != value:
        # Dotted keys and inline tables can define entries outside the extracted headers.
        header = ".".join(map(_toml_value, table))
        section = f"[{header}]\n" + "".join(
            f"{_toml_value(key)} = {_toml_value(item)}\n" for key, item in value.items()
        )
    prefix = fresh or ""
    if prefix and not prefix.endswith("\n"):
        prefix += "\n"
    return prefix + section


def restore_toml_comments(text: str, fresh: str | None, table: Sequence[str]) -> str | None:
    """Restore comments lost by CLI removal without replacing its other edits."""
    preserved = remove_toml_table(text, table, include_children=True)
    comments = {
        preserved.count("\n", 0, token.start())
        for token in _STRINGS.finditer(preserved)
        if token.group().startswith("#")
        and not preserved[preserved.rfind("\n", 0, token.start()) + 1 : token.start()].strip()
    }
    old = preserved.splitlines(keepends=True)
    new = (fresh or "").splitlines(keepends=True)
    changes = difflib.SequenceMatcher(None, old, new, autojunk=False).get_opcodes()
    for kind, start, end, _, at in reversed(changes):
        if kind in ("delete", "replace"):
            kept = [old[index] for index in range(start, end) if index in comments]
            if kept:
                if at and not new[at - 1].endswith("\n"):
                    kept.insert(0, "\n")
                if at < len(new) and not kept[-1].endswith("\n"):
                    kept.append("\n")
                new[at:at] = kept
    restored = "".join(new)
    return restored if restored or fresh is not None else None

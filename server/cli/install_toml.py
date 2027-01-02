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
    value: Any = tomllib.loads(text)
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

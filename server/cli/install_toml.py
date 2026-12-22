"""TOML table removal that preserves text outside the managed table."""

from __future__ import annotations

import re
import tomllib
from collections.abc import Sequence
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


def remove_toml_table(
    text: str, table: str | Sequence[str], *, include_children: bool = False
) -> str:
    """Remove the named table, keeping unrelated tables, comments and formatting."""
    target = _parts(f"[{table}]") if isinstance(table, str) else tuple(table)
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
    return "".join(line for index, line in enumerate(lines) if index not in removed)

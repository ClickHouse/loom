"""Scoped functions from an optional complete file listing."""

from __future__ import annotations

from collections import Counter
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from loom.pointers import implementation_path

_SCRIPT_EXTENSIONS = (
    ".ts",
    ".tsx",
    ".js",
    ".jsx",
    ".cjs",
    ".mjs",
    ".cts",
    ".mts",
    ".vue",
    ".svelte",
    ".astro",
)


def script_source(path: str) -> bool:
    return path.lower().endswith(_SCRIPT_EXTENSIONS)


@dataclass(frozen=True, slots=True)
class LocalFunction:
    path: str
    qualified: str
    start: int
    end: int


def _local(file: Mapping[str, Any], row: Any, names: Counter[str]) -> LocalFunction | None:
    if not isinstance(row, list) or len(row) != 4:
        return None
    i, relative, start, end = row
    if (
        type(i) is not int
        or not 0 <= i < len(file["declarations"])
        or not isinstance(relative, str)
        or not 0 < len(relative) <= 2048
        or relative.count("::") >= 16
        or any(not s.replace("$", "_").isidentifier() for s in relative.split("::"))
        or type(start) is not int
        or type(end) is not int
    ):
        return None
    parent = file["declarations"][i]
    owner = parent["qualified_name"]
    qualified = owner + "::" + relative
    if (
        parent["kind"] != "function"
        or parent["tier"] != "treesitter"
        or not owner.endswith("::" + parent["name"])
        or names[owner] != 1
        or len(qualified) > 2048
        or qualified in names
        or not parent["start_line"] <= start <= end <= parent["end_line"]
    ):
        return None
    return LocalFunction(file["path"], qualified, start, end)


def read_scopes(files: list[Mapping[str, Any]], remaining: int) -> tuple[LocalFunction, ...] | None:
    """An absent section gives no helpers. None means a competing name may be missing."""
    result: list[LocalFunction] = []
    expected = 0
    count = 0
    for file in files:
        if "local_functions" not in file:
            continue
        section = file["local_functions"]
        if not isinstance(section, Mapping):
            return None
        total, rows = section.get("total"), section.get("spans")
        if (
            type(total) is not int
            or not 0 < total <= remaining
            or (expected and total != expected)
            or not isinstance(rows, list)
            or not 0 < len(rows) <= total - count
        ):
            return None
        expected = total
        count += len(rows)
        path = file["path"]
        if not script_source(path):
            return None
        names = Counter(d["qualified_name"] for d in file["declarations"])
        seen: set[str] = set()
        usable = implementation_path(path)
        for row in rows:
            item = _local(file, row, names)
            if item is None or item.qualified in seen:
                return None
            seen.add(item.qualified)
            if usable:
                result.append(item)
    return tuple(result) if count == expected else None

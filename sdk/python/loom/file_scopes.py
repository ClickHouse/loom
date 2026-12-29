"""Scoped functions from an optional complete file listing."""

from __future__ import annotations

import re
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


# A word in a signature, comment or caller is not evidence of a throw.
# Match only the first statements of an indexed function. A complex condition
# or a computed message leaves the question to live search.
_START = re.compile(
    r"[ \t]*(?:async[ \t]+)?function[ \t]+(\w+)[ \t]*"
    r"\([\w$.,?: \t\[\]]*\)[ \t]*(?::[ \t]*[\w$.<>\[\]]+[ \t]*)?\{[ \t\r]*"
)
_LITERAL = r"""(?:'[^'\\\r\n]*'|"[^"\\\r\n]*")"""
_THROW = re.compile(
    r"[ \t]*if[ \t]*\([ \t]*([\w$.]+)[ \t]*\)(?:[ \t]*\{)?\s+"
    r"throw\s+new\s+\w*Error\s*\(\s*"
    rf"({_LITERAL}(?:\s*\+\s*{_LITERAL}){{0,3}})\s*\)[ \t]*;?[ \t]*(?:\r?\n|$)"
)


def error_message(static: str) -> str:
    """Join the unescaped literals accepted by leading_error before interpreting a sentence."""
    return "".join(match[0][1:-1] for match in re.finditer(_LITERAL, static))


def leading_error(lines: list[str], item: LocalFunction, name: str) -> tuple[str, str] | None:
    """Return the condition and a static message inside this declaration."""
    if item.end > len(lines) or item.end - item.start < 2:
        return None
    first = lines[item.start - 1]
    if len(first) > 512 or not (header := _START.fullmatch(first)) or header[1] != name:
        return None
    # Bound work even when many indexed spans overlap.
    body = lines[item.start : min(item.start + 8, item.end)]
    if any(len(line) > 512 for line in body):
        return None
    match = _THROW.match("\n".join(body))
    return (match[1], match[2]) if match else None

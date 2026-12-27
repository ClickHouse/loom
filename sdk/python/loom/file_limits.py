"""Evidence of a checked limit in a Java method or its private helper."""

from __future__ import annotations

import re
from collections import defaultdict
from collections.abc import Iterator, Mapping
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from loom.file_catalog import FileCatalog, _Declaration

_HEADER = re.compile(
    r"(public|private|protected) (?:final )?void (\w+)\((?:\w+ \w+)?\)"
    r"(?: throws \w+)? \{"
)
_CHECK = re.compile(r"if \(\w+(?: [+-] \d+)? (?:>=|>|==) (\w+)\) \{")
_THROW = re.compile(r"throw new \w*(?:Exception|Error)\(")
_CALL = re.compile(r"(?:this\.)?(\w+)\(([\w.]+)\);")


def _opening(lines: list[str], row: _Declaration) -> list[str]:
    if (
        row.tier != "treesitter"
        or row.kind != "function"
        or not 1 <= row.start < row.end <= len(lines)
        or not row.qualified.endswith("::" + row.path.rsplit("/", 1)[-1][:-5] + "." + row.name)
    ):
        return []
    # Bound work even when the supplied declaration spans overlap.
    first = lines[row.start - 1 : min(row.start + 16, row.end)]
    if any(len(s) > 512 or "\\u" in s for s in first):
        return []
    head = _HEADER.fullmatch(first[0].strip())
    if not head or head[2] != row.name:
        return []
    return [s.strip() for s in first if s.strip() and not s.lstrip().startswith("//")]


def _limit(opening: list[str]) -> str:
    if len(opening) >= 3 and (m := _CHECK.fullmatch(opening[1])) and _THROW.match(opening[2]):
        return m[1]
    return ""


_BINDING = re.compile(r"(?:\w+ )?\w+ = \w+(?:\(\))?;")
_CASE = re.compile(r"case [A-Za-z_]\w*:")


def _calls(opening: list[str]) -> Iterator[tuple[str, str]]:
    """Only the first call, either directly or at the start of a switch arm."""
    i = 1
    while i < len(opening):
        line = opening[i]
        if _BINDING.fullmatch(line) or line == "do {":
            i += 1
        elif re.fullmatch(r"if \(\w+ (?:==|!=) \w+\) \{", line):
            # A conditional assignment can refresh the value being dispatched.
            # Do not look for the limit check inside an arbitrary condition.
            if (
                i + 2 >= len(opening)
                or opening[i + 2] != "}"
                or not _BINDING.fullmatch(opening[i + 1])
            ):
                return
            i += 3
        elif re.fullmatch(r"switch \([A-Za-z_]\w*\) \{", line):
            if i + 1 >= len(opening) or not _CASE.fullmatch(opening[i + 1]):
                return
            i += 2
            break
        else:
            break
    if i < len(opening) and (call := _CALL.fullmatch(opening[i])):
        yield call[1], call[2]


def limit_checks(
    catalog: FileCatalog, sources: Mapping[str, str]
) -> Iterator[tuple[str, str, str, str]]:
    """Only one declaration per method name in this file, including overloads."""
    if not any(p.endswith(".java") for p in sources):
        return
    by_path: dict[str, dict[str, list[_Declaration]]] = defaultdict(lambda: defaultdict(list))
    for name, rows in catalog._owners.items():
        for row in rows:
            if row.path.endswith(".java"):
                by_path[row.path][name].append(row)
    for path, methods in by_path.items():
        candidates = [
            n for n in methods if len(catalog._owners[n]) > 1 and re.search("[a-z][A-Z]", n)
        ]
        if not candidates:
            continue
        lines = sources[path].split("\n")
        bodies = {n: _opening(lines, rows[0]) for n, rows in methods.items() if len(rows) == 1}
        for name in candidates:
            body = bodies.get(name, [])
            if bound := _limit(body):
                yield name, path, bound, ""
            for helper, arg in _calls(body):
                called = bodies.get(helper)
                if (
                    called
                    and called[0].startswith("private ")
                    and "()" not in called[0]
                    and methods[name][0].qualified.rpartition(".")[0]
                    == methods[helper][0].qualified.rpartition(".")[0]
                    and (bound := _limit(called))
                ):
                    yield name, path, bound, arg

"""Locate a guarded Go prefix slice immediately consumed by a regexp."""

from __future__ import annotations

import re
from collections import defaultdict
from collections.abc import Iterator, Mapping
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from loom.file_catalog import FileCatalog, _Declaration

_ACTION = re.compile(
    r"\b(?:(?:strip|drop|remove|trim)s? (?:the |an? )?([a-z]+)"
    r"|([a-z]+) (?:stripped|dropped|removed|trimmed))"
    r"(?: from (?:the |an? )?([a-z]+))? before (?:matching|testing|checking) "
    r"(?:the |an? )?([a-z]+)[?.]?$"
)
_OMISSION = r"(?:omits|lacks)"
_ABSENT = re.compile(
    r"(?i:if|when) (?:my|our|the|an?) ([a-z]+) (pattern|template|reference|regexp?|expression) "
    rf"{_OMISSION} (?:the |an? )?([a-z]+)"
)
_PRESENT = re.compile(
    r"(?:my|our|the|an?) ([a-z]+) (?:with|that (?:includes|contains|has)) "
    r"(?:one|(?:the |an? )?([a-z]+)) (?:still )?matches"
)


def slice_request(query: str) -> tuple[str, str, str] | None:
    """The part removed and the value tested must both be explicit."""
    if not (action := _ACTION.search(query)):
        return None
    part, value = action[1] or action[2], action[4]
    prefix = query[: action.start()]
    report, _, question = prefix.rpartition(". ")
    if re.match(rf"(?:if|when) .*\b{_OMISSION}\b", report, re.I):
        condition, _, result = report.partition(", ")
        missing, present = _ABSENT.fullmatch(condition), _PRESENT.fullmatch(result)
        if (
            not missing
            or not present
            or missing[1] != value
            or missing[3] != part
            or present[1] not in (value, "input", "request", "string", "text", "value")
            or present[1] in (missing[2], part)
            or (present[2] and present[2] != part)
            or re.search(r"\bit\b", question, re.I)
        ):
            return None
        # Only the missing part can supply "one". Both subjects still need source evidence.
        report = f"{value} {missing[2]} {part} {present[1]} matches"
        prefix = report + ". " + question
    if (
        part in (value, "prefix")
        or (action[3] and action[3] != value)
        or not re.fullmatch(
            rf"(?:where (?:does (?:it|the (?:code|(?:{value} )?matcher))|do we|is(?: the| an?)?)"
            r"|(?:which|what) file) ",
            question,
            re.I,
        )
        or re.search(
            r"[^\w ,]|\d|\b(?:and|or|no|not|other|both|after|before|never|unless|one|first|last)\b",
            report,
            re.I,
        )
        or (report and not {part, value}.issubset(re.findall("[a-z]+", report.lower())))
    ):
        return None
    return value, part, prefix


_HEADER = re.compile(r"func \((\w+) \*?(\w+)\) (\w+)\(([^()]*)\) bool \{")
_BRANCH = re.compile(r"if (\w+)\.(\w+) == (\w+) \{\n")
_EXTRACT = re.compile(r"([a-z]+) := (\w+)\((\w+)\)\n")
# Only the left slice, assigned back to the same binding. No intervening
# statements can overwrite it or turn the call into a different operation.
_SLICE = re.compile(
    r"if (\w+)\.(\w+) \{\n"
    r'if (\w+) := strings\.(?:Last)?Index\(([a-z]+), "[^"\\\n]"\); \3 (?:!= -1|>= 0) \{\n'
    r"\4 = \4\[:\3\]\n\}\n\}\nreturn \1\.(\w+)\.MatchString\(\4\)\n\}(?=\n|\Z)"
)


def _cut(body: str, params: str, structure: list[str]) -> re.Match[str] | None:
    """Start at method entry or its first dispatch branch, never inside a later block."""
    branch = _BRANCH.match(body)
    offset = branch.end() if branch else 0
    extract = _EXTRACT.match(body, offset)
    if extract:
        offset = extract.end()
    cut = _SLICE.match(body, offset) if branch else _SLICE.fullmatch(body, offset)
    if not cut:
        return None
    value = cut[4]
    if branch and (
        branch[1] != cut[1]
        or not branch[3].endswith(value.capitalize())
        or not any(re.fullmatch(rf"{branch[2]} \w+", field) for field in structure)
        or cut.end() == len(body)
    ):
        return None
    arguments = params.split(", ")
    if not extract:
        return cut if value + " string" in arguments else None
    if (
        extract[1] != value
        or not extract[2].endswith(value.capitalize())
        or not any(re.fullmatch(rf"{extract[3]} \*?(?:\w+\.)?\w+", arg) for arg in arguments)
    ):
        return None
    return cut


def _span(lines: list[str], row: _Declaration) -> str:
    if (
        row.tier != "treesitter"
        or not 1 <= row.start < row.end <= len(lines)
        or row.end - row.start > 64
    ):
        return ""
    block = lines[row.start - 1 : row.end]
    if block[-1] != "}" or "}" in block[:-1] or any(len(s) > 512 for s in block):
        return ""
    return "\n".join(s.strip() for s in block if s.strip() and not s.lstrip().startswith("//"))


def _sites(text: str, rows: list[_Declaration]) -> Iterator[tuple[str, str]]:
    # Raw literals and block comments can contain convincing code at line starts.
    if "`" in text or "/*" in text:
        return
    header = [
        s.strip()
        for s in text.partition("\n)")[0].split("\n")
        if s.strip() and not s.lstrip().startswith("//")
    ]
    if (
        len(header) < 4
        or not re.fullmatch(r"package \w+", header[0])
        or header[1] != "import ("
        or not {'"strings"', '"regexp"'}.issubset(header)
        or any(not re.fullmatch(r'"[\w./-]+"', item) for item in header[2:])
    ):
        return
    lines = text.replace("\r\n", "\n").split("\n")
    structs = {r.qualified: _span(lines, r) for r in rows if r.kind == "struct"}
    for r in rows:
        if r.kind != "function" or not (method := _span(lines, r)):
            continue
        first, _, body = method.partition("\n")
        signature = _HEADER.fullmatch(first)
        if not signature or signature[3] != r.name:
            continue
        receiver, owner, _, params = signature.groups()
        typename, _, name = r.qualified.rpartition("::")
        structure = [" ".join(line.split()) for line in structs.get(typename, "").splitlines()]
        if (
            name != r.name
            or receiver == "strings"
            or not typename.endswith("::" + owner)
            or not structure
            or structure[0] != "type " + owner + " struct {"
            or re.search(rf"\b(?:{receiver}|strings)\b(?!\.)", params + "\n" + body)
        ):
            continue
        if match := _cut(body, params, structure):
            subject, guard, index, value, pattern = match.groups()
            suffix = re.fullmatch(rf"(?:[a-zA-Z]*{value.capitalize()}|{value})([A-Z][a-z]+)", guard)
            if (
                receiver == subject
                and suffix
                and index != value
                and guard + " bool" in structure
                and pattern + " *regexp.Regexp" in structure
            ):
                yield value, suffix[1].lower()


def slice_sites(catalog: FileCatalog, sources: Mapping[str, str]) -> Iterator[tuple[str, str, str]]:
    if not all(path.endswith(".go") for path in sources):
        return
    grouped: dict[str, list[_Declaration]] = defaultdict(list)
    for group in catalog._owners.values():
        for row in group:
            grouped[row.path].append(row)
    for path, text in sources.items():
        if "MatchString(" in text and "Index(" in text:
            for value, part in _sites(text, grouped[path]):
                yield value, part, path

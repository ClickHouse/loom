"""Locate a guarded Go prefix slice immediately consumed by a regexp."""

from __future__ import annotations

import re
from collections import defaultdict
from collections.abc import Callable, Iterator, Mapping
from typing import TYPE_CHECKING, NamedTuple

from loom.file_intent import sentences

if TYPE_CHECKING:
    from loom.file_catalog import FileCatalog, _Declaration

_REMOVE = re.compile(
    r"\b(?:(?:strip|drop|remove|trim)s? (?:the |an? )?([a-z]+)"
    r"|([a-z]+) (?:(?P<aux>is|gets|get) )?(?:stripped|dropped|removed|trimmed))"
    r"(?: from (?:the |an? )?(?:(?P<carrier>[a-z]+) )?(?P<source>[a-z]+))?$"
)
_MATCH = re.compile(
    r"(?:matching|testing|checking|comparing|it (?:matches|checks|compares)) (?:the |an? )?([a-z]+)"
    r"|(?:the |an? )?([a-z]+) (?:is|gets) (?:matched|tested|checked)"
)
_FIND = r"(?:find|show(?: me| us)?|locate|identify|point out)"
_OMISSION = r"(?:omits|lacks|has no|(?:does not|doesn't) (?:include|contain|have))"
_REFERENCE = r"(?:pattern|template|reference|regexp?|expression)"
_TARGET = rf"(?:my|our|the|an?) ([a-z]+) ({_REFERENCE})"
_ABSENT = re.compile(rf"{_TARGET} (?:without|(?:that )?{_OMISSION}) (?:the |an? )?([a-z]+)")
_LEFT_OUT = re.compile(
    rf"{_TARGET},? (?:even though|though|but|yet) (?:i|we) left (?:the |an? )?([a-z]+) "
    r"out of (?:my|our|the) (?:\1 )?\2"
)
_PRESENT = re.compile(
    r"(?:my|our|the|an?) ([a-z]+) (?:with|that (?:includes|contains|has)) "
    r"(?:one|(?:the |an? )?([a-z]+))"
)


class _Removal(NamedTuple):
    value: str
    part: str
    subject: str
    carrier: str | None
    cuts_input_first: bool


def _operands(action: str) -> _Removal | None:
    """Use the temporal relation, even when the comparison clause comes first."""
    sides = re.split(r"\b(before|after) ", action)
    if len(sides) != 3:
        return None
    removal, order, test = sides
    if not removal:
        test, _, removal = test.partition(", ")
    cut = _REMOVE.search(removal.rstrip())
    if not cut:
        return None
    part = cut[1] or cut[2]
    subject = re.sub(rf"^{_FIND} (?=where )", "", removal[: cut.start()].rstrip())
    location = re.fullmatch(r"where in the ([a-z]+) matcher (does|is)(?: the| an?)?", subject)
    if matched := _MATCH.fullmatch(test):
        value = matched[1] or matched[2]
        if value == "it":
            value = cut["source"]
    elif location and test in ("the comparison", "the match"):
        value = location[1]
    else:
        return None
    if not value or part in (value, "prefix", "it"):
        return None
    relation = _Removal(
        value, part, subject, cut["carrier"], order == "before" and cut["source"] in (None, value)
    )
    if location:
        expected = "get" if location[2] == "does" else None
        if not cut[2] or location[1] != value or cut["aux"] != expected:
            return None
        return relation
    if cut[2]:
        if cut["aux"] == "get":
            return None
        valid = re.fullmatch(r"where(?:'s| is)?(?: the| an?)?", subject)
    else:
        valid = re.fullmatch(
            rf"(?:where (?:does )?(?:it|the (?:code|(?:{value} )?matcher))|where do we"
            rf"|(?:which|what) file|{_FIND} the (?:file|code) that)",
            subject,
        )
    return relation if valid else None


def _single_removal(query: str) -> _Removal | None:
    parts = sentences(query)
    return _operands(parts[0].action.lower()) if len(parts) == 1 else None


def split_matcher(query: str, paths: tuple[str, ...], catalog: FileCatalog) -> bool:
    """A type name cannot establish which of its files implements a different operation."""
    if len(paths) != 1 or not paths[0].endswith(".go") or "matcher" not in query.lower():
        return False
    cut = _single_removal(query)
    if not cut or cut.cuts_input_first or "matcher" not in cut.subject:
        return False
    owners = {
        row.qualified
        for name, group in catalog._owners.items()
        if name.lower() == cut.value + "matcher"
        for row in group
        if row.path == paths[0] and row.kind == "struct"
    }
    return bool(owners) and any(
        row.path != paths[0]
        and row.kind in ("function", "method")
        and row.qualified.rpartition("::")[0] in owners
        for group in catalog._owners.values()
        for row in group
    )


def conflicting_slice(query: str) -> str | None:
    """Return the verified slice key that would contradict this single action."""
    if not (cut := _single_removal(query)):
        return None
    if cut.cuts_input_first:
        return cut.part + "." + cut.value
    return cut.value + "." + cut.part


def _context(report: str, cut: _Removal) -> str | None:
    """A missing part belongs to the reference. The incoming value must carry it."""
    value, part, subject, carrier, _ = cut
    question = re.match(r"(?:how|why) (?:does|can) ", report)
    observed = " out of " in report
    if observed:
        result, _, condition = report.partition(" matches ")
        result = result.removesuffix(" still")
    elif question:
        result, _, condition = report[question.end() :].partition(" match ")
    elif re.match(r"(?:if|when) ", report):
        condition, _, result = report.partition(" ")[2].partition(", ")
    elif ", but " in report:
        condition, _, result = report.partition(", but ")
    else:
        result, _, condition = report.partition(" when ")
    if question or observed or re.search(rf"\b{_OMISSION}\b", condition):
        if not (question or observed):
            if not result.endswith(" matches"):
                return None
            result = result.removesuffix(" matches").removesuffix(" still")
        missing = (_LEFT_OUT if observed else _ABSENT).fullmatch(condition)
        present = _PRESENT.fullmatch(result)
        if (
            not missing
            or not present
            or missing[1] != value
            or (observed and (present[2] != part or missing[3] != part))
            or (missing[3] != part and not (missing[3] == "one" and present[2] == part))
            or present[1] not in (value, "input", "request", "string", "text", "value")
            or (carrier and carrier != present[1])
            or present[1] in (missing[2], part)
            or (present[2] and present[2] != part)
            or "it" in subject.split()
        ):
            return None
        # Keep both explicit roles, even when a pronoun refers to one of them.
        return " ".join((value, missing[2], part, present[1], "match"))
    # A qualified input or an implicit comparison needs an explicit match in the report.
    if carrier or subject.startswith("where in "):
        return None
    # A missing operand may occur only in the contrast, where matching a
    # single contextual word such as "pattern" cannot establish its identity.
    if contrast := re.search(r"\b(?:even though|though|whereas|but|yet) ", report):
        primary, reference = report[: contrast.start()], report[contrast.end() :]
        if re.search(rf"\b(?:has none|{_OMISSION})\b", reference) and not (
            re.search(rf"\b(?:with|has|includes|contains) (?:the |an? )?{part}\b", primary)
            and re.fullmatch(
                rf"(?:my|our|the|an?) (?:{value} )?{_REFERENCE} "
                rf"(?:has none|{_OMISSION} (?:the |an? )?{part})",
                reference,
            )
        ):
            return None
    if re.search(
        r"[^\w ,]|\d|\b(?:and|or|no|not|other|both|after|before|never|unless|one|first|last)\b",
        report,
    ) or (report and not {part, value}.issubset(re.findall("[a-z]+", report))):
        return None
    return report


def slice_request(query: str) -> tuple[str, str, str, str | None] | None:
    """The part removed and the value tested must both be explicit."""
    parts = sentences(query)
    if not 1 <= len(parts) <= 2:
        return None
    if len(parts) == 2 and (first := _operands(parts[0].action.lower())) and first.cuts_input_first:
        parts = parts[::-1]
    if len(parts) == 2 and parts[0].asked and not re.match(r"(?:how|why) ", parts[0].lower):
        return None
    if not (cut := _operands(parts[-1].action.lower())) or not cut.cuts_input_first:
        return None
    report = _context(parts[0].lower if len(parts) == 2 else "", cut)
    if report is None:
        return None
    # The action is already checked. Keep its named subject as source evidence.
    context = " ".join((report, cut.subject.partition("the ")[2])).strip()
    return cut.value, cut.part, context, cut.carrier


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


def _cut(
    body: str, params: str, structure: list[str]
) -> tuple[re.Match[str], tuple[str, ...]] | None:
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
        return (cut, ()) if value + " string" in arguments else None
    if extract[1] != value or not extract[2].endswith(value.capitalize()):
        return None
    # Only the argument passed to the extractor can identify the carrier.
    for arg in arguments:
        if param := re.fullmatch(rf"{extract[3]} \*?(?:\w+\.)?(\w+)", arg):
            return cut, (extract[3].lower(), param[1].lower())
    return None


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


class SliceSite(NamedTuple):
    path: str
    exclusive: bool
    carriers: frozenset[bytes]


def _sites(
    text: str, rows: list[_Declaration], digest: Callable[[str], bytes]
) -> Iterator[tuple[str, str, SliceSite]]:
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
    single = sum(r.kind in ("function", "method") for r in rows) == 1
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
        if found := _cut(body, params, structure):
            match, carriers = found
            subject, guard, index, value, pattern = match.groups()
            suffix = re.fullmatch(rf"(?:[a-zA-Z]*{value.capitalize()}|{value})([A-Z][a-z]+)", guard)
            if (
                receiver == subject
                and suffix
                and index != value
                and guard + " bool" in structure
                and pattern + " *regexp.Regexp" in structure
            ):
                # A verified branch is positive evidence. Only a complete
                # method with no competing functions can rule out another order.
                remaining = body[match.end() :]
                exclusive = single and remaining in ("", "\nreturn false\n}", "\nreturn true\n}")
                yield (
                    value,
                    suffix[1].lower(),
                    SliceSite(r.path, exclusive, frozenset(map(digest, carriers))),
                )


def slice_sites(
    catalog: FileCatalog, sources: Mapping[str, str], digest: Callable[[str], bytes]
) -> Iterator[tuple[str, str, SliceSite]]:
    if not all(path.endswith(".go") for path in sources):
        return
    grouped: dict[str, list[_Declaration]] = defaultdict(list)
    for group in catalog._owners.values():
        for row in group:
            grouped[row.path].append(row)
    for path, text in sources.items():
        if "MatchString(" in text and "Index(" in text:
            yield from _sites(text, grouped[path], digest)

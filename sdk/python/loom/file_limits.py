"""Evidence of a checked limit in a Java method or its private helper."""

from __future__ import annotations

import re
from collections import Counter, defaultdict
from collections.abc import Iterator, Mapping
from typing import TYPE_CHECKING

from loom.file_endpoints import _parser, _statements, _text, _walk

if TYPE_CHECKING:
    from tree_sitter import Node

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
_CASE = re.compile(r"case ([A-Za-z_]\w*):")
_CHAR = re.compile(r"case '([()[\]{}])'")
_TOKEN = re.compile(r"(\w+) = (\w+);")
_DELIMITERS = {
    "[": "opening bracket",
    "]": "closing bracket",
    "{": "opening brace",
    "}": "closing brace",
    "(": "opening parenthesis",
    ")": "closing parenthesis",
}
_ASSIGN = re.compile(r"(?:int )?(\w+) = (\w+)\(\);")
_SAMPLE = re.compile(r"int (\w+) = (\w+)\((?:true|false)?\);")
_CONST = re.compile(r"(?:private )?static final int (\w+) = \d+;")


def _survives(steps: list[Node], local: str, glyph: str) -> bool:
    """Follow only branches decidable for this one character."""
    pending = list(reversed(steps))
    work = 0
    while pending and work < 64:
        work += 1
        step = pending.pop()
        if step.type == "block":
            pending.extend(reversed(_statements(step)))
        elif step.type == "if_statement":
            condition = _text(step.child_by_field_name("condition"))
            terms = condition[1:-1].split(" || ")
            choices = [re.fullmatch(rf"{local} == '([^'\\]|\\[nrt])'", item) for item in terms]
            if not all(choices):
                return False
            hit = any(test and test[1] == glyph for test in choices)
            side = step.child_by_field_name("consequence" if hit else "alternative")
            if side:
                pending.append(side)
        elif step.type == "return_statement":
            return _text(step) == f"return {local};"
        else:
            # Advancing a scanner's cursor cannot overwrite the character.
            save = re.fullmatch(r"(\w+) = (\w+);", _text(step))
            if not save or local in save.groups():
                return False
    return False


def _reads_input(method: Node) -> set[str]:
    """Keep the character values that reach an unchanged return."""
    body = _statements(method.child_by_field_name("body"))
    for i, step in enumerate(body):
        if (
            step.type == "while_statement"
            and _text(step.child_by_field_name("condition")) == "(true)"
        ):
            body = _statements(step.child_by_field_name("body"))
            # A buffer refill may precede the read on cursor exhaustion.
            if (
                body
                and body[0].type == "if_statement"
                and not body[0].child_by_field_name("alternative")
            ):
                equal = re.fullmatch(
                    r"\((\w+) == (\w+)\)", _text(body[0].child_by_field_name("condition"))
                )
                if equal and equal[1] != equal[2]:
                    body = body[1:]
            break
        if step.type != "local_variable_declaration":
            body = body[i:]
            break
        if any(n.type == "array_access" for n in _walk(step)):
            body = body[i:]
            break
    if not body:
        return set()
    read = r"\w+\[\w+(?:\+\+)?\];"
    if re.fullmatch(rf"return {read}", _text(body[0])):
        return set(_DELIMITERS)
    if m := re.fullmatch(rf"(?:int|char) (\w+) = {read}", _text(body[0])):
        return {char for char in _DELIMITERS if _survives(body[1:], m[1], char)}
    return set()


def _refresh(opening: list[str], i: int, label: str) -> str:
    """Follow the final assignment to the local consumed by this switch."""
    guarded = opening[i - 1] == "}"
    line = opening[i - 2] if guarded else opening[i - 1]
    read = _ASSIGN.fullmatch(line)
    if not read or opening[i] != f"switch ({read[1]}) {{":
        return ""
    if not guarded:
        return read[2] if line.startswith("int ") else ""
    if i < 5 or line.startswith("int "):
        return ""
    initial = re.fullmatch(rf"int {read[1]} = ([a-z]\w*);", opening[i - 4])
    check = re.fullmatch(rf"if \({read[1]} == ([A-Z]\w*)\) \{{", opening[i - 3])
    return read[2] if initial and check and check[1] != label else ""


def _events(
    method: Node, constants: set[str], readers: dict[str, set[str]]
) -> Iterator[tuple[str, str]]:
    """Only a live top-level switch on a freshly read character can issue a token."""
    if (
        _text(method.child_by_field_name("parameters")) != "()"
        or _text(method.child_by_field_name("type")) != "int"
    ):
        return
    body = _statements(method.child_by_field_name("body"))
    for i, step in enumerate(body):
        # An earlier conditional, loop or exit can make the arm unreachable.
        if step.type not in {"local_variable_declaration", "switch_expression"}:
            return
        if not i or step.type != "switch_expression":
            continue
        sample = _SAMPLE.fullmatch(_text(body[i - 1]))
        if (
            not sample
            or sample[2] not in readers
            or _text(step.child_by_field_name("condition")) != "(" + sample[1] + ")"
        ):
            continue
        for group in _statements(step.child_by_field_name("body")):
            arm = _statements(group)
            if len(arm) != 3 or not (char := _CHAR.fullmatch(_text(arm[0]))):
                continue
            token = _TOKEN.fullmatch(_text(arm[1]))
            if (
                token
                and char[1] in readers[sample[2]]
                and token[2] in constants
                and _text(arm[2]) == f"return {token[1]};"
            ):
                yield token[2], _DELIMITERS[char[1]]


def _delimiters(source: str, path: str) -> dict[tuple[str, str], str]:
    """Join a producer and its switch by the same unshadowed class constant."""
    if (
        len(source) > 128 * 1024
        or re.search(r"(?<!\\)(?:\\\\)*\\u+00(?:0[aAdD]|22|27|2[aAfF]|5[cC])", source)
        or not (parser := _parser())
    ):
        return {}
    root = parser.parse(source.encode()).root_node
    classes = [n for n in root.named_children if n.type == "class_declaration"]
    if (
        root.has_error
        or len(classes) != 1
        or _text(classes[0].child_by_field_name("name")) + ".java" != path.rsplit("/", 1)[-1]
    ):
        return {}
    members = _statements(classes[0].child_by_field_name("body"))
    names = Counter(
        _text(n.child_by_field_name("name"))
        for n in _walk(classes[0])
        if n.type
        in {
            "variable_declarator",
            "formal_parameter",
            "catch_formal_parameter",
            "enhanced_for_statement",
            "method_declaration",
        }
    )
    constants = {
        c[1]
        for n in members
        if n.type == "field_declaration" and (c := _CONST.fullmatch(_text(n))) and names[c[1]] == 1
    }
    readers = {
        name: _reads_input(m)
        for m in members
        if m.type == "method_declaration"
        and names[name := _text(m.child_by_field_name("name"))] == 1
    }

    found: dict[tuple[str, str], str] = {}
    for method in members:
        if method.type != "method_declaration":
            continue
        name = _text(method.child_by_field_name("name"))
        if names[name] != 1:
            continue
        for token, event in _events(method, constants, readers):
            key = name, token
            found[key] = "" if key in found else event
    return found


def _calls(opening: list[str]) -> Iterator[tuple[str, str, tuple[str, str]]]:
    """Only the first call, either directly or at the start of a switch arm."""
    event = ("", "")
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
            if i + 1 >= len(opening) or not (branch := _CASE.fullmatch(opening[i + 1])):
                return
            event = _refresh(opening, i, branch[1]), branch[1]
            i += 2
            break
        else:
            break
    if i < len(opening) and (call := _CALL.fullmatch(opening[i])):
        yield call[1], call[2], event


def limit_checks(
    catalog: FileCatalog, sources: Mapping[str, str]
) -> Iterator[tuple[str, str, str, str, str]]:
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
        events: dict[tuple[str, str], str] | None = None
        for name in candidates:
            body = bodies.get(name, [])
            if bound := _limit(body):
                yield name, path, bound, "", ""
            for helper, arg, label in _calls(body):
                called = bodies.get(helper)
                if (
                    called
                    and called[0].startswith("private ")
                    and "()" not in called[0]
                    and methods[name][0].qualified.rpartition(".")[0]
                    == methods[helper][0].qualified.rpartition(".")[0]
                    and (bound := _limit(called))
                ):
                    if label[0] and events is None:
                        events = _delimiters(sources[path], path)
                    yield name, path, bound, arg, events.get(label, "") if events else ""

"""Evidence of a checked limit in a Java method or its private helper."""

from __future__ import annotations

import re
from collections import defaultdict
from collections.abc import Iterator, Mapping
from typing import TYPE_CHECKING

from loom.file_endpoints import _parser, _text, _walk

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
_CASE = re.compile(r"case [A-Za-z_]\w*:")


_REFRESH = re.compile(
    r"int (\w+) = (\w+); if \(\1 == \w+\) \{ \1 = (\w+)\(\); \} "
    r"switch \(\1\) \{ case (\w+):"
)
_READ = re.compile(r"(?:int|char) (\w+) = (\w+)\((true|false)?\);")
_NEXT = r"\w+\[\w+\+\+\]"


def _preserves(steps: list[Node], value: str, symbol: str) -> bool:
    """Follow the fallthrough for this character, never a different character's return."""
    for i, step in enumerate(steps):
        last = i == len(steps) - 1
        if last and _text(step) == f"return {value};":
            return True
        if step.type != "if_statement":
            return False
        arm: Node | None = step
        while arm and arm.type == "if_statement":
            condition = _text(arm.child_by_field_name("condition"))
            if not condition.startswith("(") or not condition.endswith(")"):
                return False
            # A filter may consume whitespace or a comment marker. Require
            # each excluded character to be known and distinct from the input.
            for term in condition[1:-1].split(" || "):
                char = re.fullmatch(rf"{value} == '([^'\\]|\\[nrtfb])'", term)
                if not char or char[1] == symbol:
                    return False
            arm = arm.child_by_field_name("alternative")
        if arm is None:
            continue
        # A reader can publish the updated cursor before returning the character.
        if not last or arm.type != "block":
            return False
        body = arm.named_children
        if (
            len(body) == 2
            and (write := re.fullmatch(r"(\w+) = (\w+);", _text(body[0])))
            and value not in write.groups()
        ):
            body = body[1:]
        return len(body) == 1 and _text(body[0]) == f"return {value};"
    return False


def _returns_input(body: Node, symbol: str) -> bool:
    """Keep the consumed element and its return in the same scope."""
    if re.fullmatch(rf"\{{\s*return {_NEXT};\s*\}}", _text(body)):
        return True
    steps = [n for n in body.named_children if not n.is_extra]
    loops = [i for i, n in enumerate(steps) if n.type == "while_statement"]
    if loops:
        i = loops[0]
        loop = steps[i]
        if (
            len(loops) != 1
            or any(n.type != "local_variable_declaration" for n in steps[:i])
            or _text(loop.child_by_field_name("condition")) != "(true)"
            or not (block := loop.child_by_field_name("body"))
            or block.type != "block"
        ):
            return False
        steps = [n for n in block.named_children if not n.is_extra]
        # An initial refill can break out of the loop on end of input.
        if (
            steps
            and steps[0].type == "if_statement"
            and re.fullmatch(r"\(\w+ == \w+\)", _text(steps[0].child_by_field_name("condition")))
            and not any(
                n.type in ("return_statement", "continue_statement") for n in _walk(steps[0])
            )
        ):
            steps = steps[1:]
    return bool(
        len(steps) >= 2
        and steps[0].type == "local_variable_declaration"
        and (read := re.fullmatch(rf"(?:char|int) (\w+) = {_NEXT};", _text(steps[0])))
        and _preserves(steps[1:], read[1], symbol)
    )


def _returned_symbol(block: Node, cache: str, label: str) -> tuple[str, str, bool] | None:
    """Match a character switch on a fresh read, directly in the scanner body."""
    symbols = []
    for node in block.named_children:
        if (
            node.type != "switch_expression"
            or not (previous := node.prev_named_sibling)
            or not (read := _READ.fullmatch(_text(previous)))
            or _text(node.child_by_field_name("condition")) != f"({read[1]})"
            or not (arms := node.child_by_field_name("body"))
        ):
            continue
        for group in arms.named_children:
            if group.type != "switch_block_statement_group" or group.named_child_count != 3:
                continue
            case, *steps = group.named_children
            if (char := re.fullmatch(r"case '(.)'", _text(case))) and [
                _text(step) for step in steps
            ] == [f"{cache} = {label};", f"return {cache};"]:
                symbols.append((char[1], read[2], bool(read[3])))
    return symbols[0] if len(symbols) == 1 else None


def _method(
    lines: list[str], rows: list[_Declaration], owner: _Declaration, name: str, flag: bool
) -> Node | None:
    if len(rows) != 1:
        return None
    row = rows[0]
    if (
        row.kind != "function"
        or row.tier != "treesitter"
        or row.qualified != owner.qualified.rpartition(".")[0] + "." + name
        or not 1 <= row.start <= row.end <= len(lines)
        or row.end - row.start > 256
    ):
        return None
    source = "\n".join(lines[row.start - 1 : row.end])
    if len(source) > 16384 or "\\u" in source or not (parser := _parser()):
        return None
    root = parser.parse(source.encode()).root_node
    if root.has_error or len(root.named_children) != 1:
        return None
    method = root.named_children[0]
    params = _text(method.child_by_field_name("parameters"))
    if (
        method.type != "method_declaration"
        or _text(method.child_by_field_name("name")) != row.name
        or not re.fullmatch(r"\(boolean \w+\)" if flag else r"\(\)", params)
        or _text(method.child_by_field_name("type")) != "int"
        or not (body := method.child_by_field_name("body"))
    ):
        return None
    return body


def _received(
    lines: list[str],
    methods: Mapping[str, list[_Declaration]],
    owner: _Declaration,
    refresh: re.Match[str],
) -> str:
    block = _method(lines, methods.get(refresh[3], []), owner, refresh[3], False)
    if not block or not (step := _returned_symbol(block, refresh[2], refresh[4])):
        return ""
    char, read, flag = step
    source = _method(lines, methods.get(read, []), owner, read, flag)
    return char if source and _returns_input(source, char) else ""


def _calls(opening: list[str]) -> Iterator[tuple[str, str, re.Match[str] | None]]:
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
        yield call[1], call[2], _REFRESH.fullmatch(" ".join(opening[i - 6 : i])) if i >= 7 else None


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
    scans = 0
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
                yield name, path, bound, "", ""
            for helper, arg, refresh in _calls(body):
                called = bodies.get(helper)
                if (
                    called
                    and called[0].startswith("private ")
                    and "()" not in called[0]
                    and methods[name][0].qualified.rpartition(".")[0]
                    == methods[helper][0].qualified.rpartition(".")[0]
                    and (bound := _limit(called))
                ):
                    symbol = ""
                    # Bound optional scanner parses even for overlapping declaration spans.
                    if refresh and scans < 8:
                        scans += 1
                        symbol = _received(lines, methods, methods[name][0], refresh)
                    yield name, path, bound, arg, symbol

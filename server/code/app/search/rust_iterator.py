"""Select the Rust iterator that produces a factory's results."""

from __future__ import annotations

import re
from typing import NamedTuple

from server.code.app.search.result_windows import BuilderWindow, ResultWindow
from server.code.app.search.rust_evidence import (
    _INERT,
    _declares,
    _function,
    _outline,
    _Pool,
    _selection,
    _source,
    _unique_name,
)
from server.code.app.search.state import _POOL
from server.code.domain.units import CodeUnit

_FACTORY = re.compile(
    r"pub\s+fn\s+\w+\(\s*(?P<arg>\w+)\s*:\s*(?P<input>&?[\w:]+)"
    r"(?:\s*,\s*(?P<field>\w+)\s*:\s*(?P<options>[A-Z]\w*))?\s*,?\s*\)\s*->\s*"
    r"Result\s*<\s*(?P<owner>[A-Z]\w*)\s*,\s*(?P<error>[\w:]+|\(\))\s*>\s*\{"
)
_CONSTRUCTION = re.compile(r"\bOk\s*\(\s*([A-Z]\w*)\s*\{([^{}]*)\}\s*\)\s*\}$")
_FORWARD = re.compile(
    r"\s*([a-z_]\w*)\(\s*(\w+)\s*,\s*([A-Z]\w*)::(?:new|default)\(\s*\)\s*\)\s*\}"
)
_MUTATE = re.compile(r"(?<![\w.:])([a-z_]\w*)\(\s*&mut\s+self\.(\w+)\s*,([^;(){}]*)\)\s*;")
_EXIT = re.compile(r"\breturn\b|\?")
_LOCAL_FN = re.compile(r"(?:\s*#\[[^\]]*\])*\s*fn\b")


class IteratorEvidence(NamedTuple):
    selected: tuple[int, ...]
    windows: dict[str, ResultWindow]


def _factory(unit: CodeUnit) -> re.Match[str] | None:
    # Local functions can prepare the input. A local type can hide the returned type.
    code = _function(unit, leaf=True)
    if code.count("\n") != unit.end_line - unit.start_line or re.search(
        r"\b(?:use|mod|struct|enum|type|trait|impl|union|macro_rules)\b", code
    ):
        return None
    return _FACTORY.match(code)


def _struct(pool: _Pool, owner: str, path: str) -> str:
    unit = pool.one(owner)
    if not unit or unit.path != path or unit.kind != "class_skeleton":
        return ""
    source = _INERT.sub(" ", _source(unit))
    if "/*" in source:
        return ""
    match = re.fullmatch(rf"(?:pub\s+)?struct\s+{owner}\s*\{{([^{{}}#]*)\}}", source)
    return match[1] if match else ""


def _types(declarations: str) -> dict[str, str]:
    # A tuple or a generic can contain commas. Split only at the next name and colon.
    parts = re.split(r"(?:^|,)\s*(?:pub\s+)?(\w+)\s*:(?!:)", declarations.strip().rstrip(","))
    names = parts[1::2]
    if parts[0] or len(set(names)) != len(names):
        return {}
    return {name: "".join(typ.split()) for name, typ in zip(names, parts[2::2], strict=True)}


def _iterator(pool: _Pool, owner: str, path: str) -> tuple[CodeUnit, str] | None:
    block = pool.one(f"{owner}::impl Iterator")
    header = rf"\s*impl\s+(?:(?:std|core)::iter::)?Iterator\s+for\s+{owner}\s*\{{"
    if (
        not block
        or block.path != path
        or not (outline := _outline(block, header))
        or not _declares(block, outline, "next")
        or (re.match(r"\s*impl\s+Iterator\b", outline) and "Iterator" in pool.by_name)
        or not (item := re.search(r"\btype\s+Item\s*=\s*([^;{}]+);", outline))
        or not (method := pool.member(block, owner, "next"))
        or not (code := _function(method, receiver=True))
        or code.count("\n") != method.end_line - method.start_line
        or not (
            result := re.match(
                r"fn\s+next\(\s*&mut\s+self\s*\)\s*->\s*Option\s*<([^{}]+)>\s*\{", code
            )
        )
        or "".join(result[1].split()) not in {"Self::Item", "".join(item[1].split())}
    ):
        return None
    return method, code


def _forwarded(
    pool: _Pool, entry: CodeUnit, header: re.Match[str]
) -> tuple[CodeUnit, re.Match[str]] | None:
    call = _FORWARD.fullmatch(header.string, header.end())
    if (
        not call
        or call[2] != header["arg"]
        or call[1] == header["arg"]
        or not (builder := pool.one(call[1], entry.path))
        or not (target := _factory(builder))
        or target["options"] != call[3]
        or any(header[key] != target[key] for key in ("input", "owner", "error"))
    ):
        return None
    return builder, target


def _has_macro(code: str) -> bool:
    # Ignore simple assertions. Other macros can contain apparent calls or introduce bindings.
    plain = re.sub(r"\b(?:debug_)?assert!\([^;{}]*\);", "", code)
    return bool(re.search(r"\w+\s*!\s*[({\[]|#\s*\[", plain))


def _rebound(name: str, body: str) -> bool:
    return bool(
        re.search(rf"\blet\s+[^;=]*\b{name}\b", body)
        or re.search(rf"\b{name}\b\s*\)[^;{{]*(?:=>|\bin\b)", body)
    )


def _feeds_iterator(code: str, field: str, calls: list[re.Match[str]]) -> bool:
    """The mutated collection must also supply items to the iterator."""
    value = calls[0][2]
    read = re.compile(rf"\bself\.{value}\.(?:pop(?:_front|_back)?|next)\s*\(\s*\)")
    if not (item := read.search(code, calls[0].end())):
        return False
    # A later predicate can filter a popped item. A second free function
    # receiving the options can choose the item instead of the mutating helper.
    passed = {m.start() + m[0].rindex(f"self.{field}") for m in calls}
    stack: list[int] = []
    for token in re.finditer(rf"[()]|\bself\.{field}\b", code):
        if token[0] == "(":
            stack.append(token.start())
        elif token[0] == ")":
            if not stack:
                return False
            stack.pop()
        elif token.start() not in passed:
            if (
                token.start() < item.end()
                or not stack
                or not re.search(
                    r"\bif\s+self\.\w+(?:\[\w+\])?\.\w+\s*$",
                    code[max(0, stack[-1] - 128) : stack[-1]],
                )
                or "&mut" in code[stack[-1] : token.start()]
            ):
                return False
    return True


def _option_reader(
    pool: _Pool,
    method: CodeUnit,
    code: str,
    field: str,
    fields: dict[str, str],
    options: frozenset[str],
) -> tuple[CodeUnit, int] | None:
    if (
        _has_macro(code)
        or re.search(rf"self\.{field}\b(?!\s*[,)])", code)
        or re.search(rf"&\s*mut\s+self\.{field}\b", code)
    ):
        return None
    calls = [
        m
        for m in _MUTATE.finditer(code)
        if m[3].strip().rstrip(",").rsplit(",", 1)[-1].strip() == f"self.{field}"
        and code[: m.start()].rstrip().endswith(("{", ";", "}"))
    ]
    if len({(m[1], m[2]) for m in calls}) != 1 or not _feeds_iterator(code, field, calls):
        return None
    call = calls[0]
    name = call[1]
    if (
        len(re.findall(rf"\b{name}\b", code)) != len(calls)
        or not (helper := pool.one(name, method.path))
        or not (source := _function(helper))
    ):
        return None
    signature, _, body = source.partition("{")
    params = _types(signature.partition("(")[2].rstrip().removesuffix(")"))
    if (
        not re.search(r"\(\s*\w+\s*:\s*&mut\b", signature)
        or not signature.rstrip().endswith(")")
        or any(len(params) != 2 + m[3].strip().rstrip(",").count(",") for m in calls)
        or call[2] not in fields
        or next(iter(params.values())) != "&mut" + fields[call[2]]
        or _has_macro(body)
    ):
        return None
    arg = next(reversed(params))
    # A shadowing local or a closure argument can read a different option value.
    if (
        params[arg] != fields[field]
        or _rebound(arg, body)
        or re.search(rf"\b{arg}\b(?!\s*[.)])", body)
    ):
        return None
    guards = re.findall(rf"\bif\s+!?{arg}\.(\w+)\s*\{{", body)
    if not options.issubset(guards):
        return None
    return helper, call.start()


def _prefix(method: CodeUnit, code: str, call: int) -> tuple[int, int] | None:
    """Keep the whole branch that produces the first success, including nested guards."""
    start = code.index("{") + 1
    first = len(code) - len(code[start:].lstrip())
    done = re.search(r"\breturn\s+Some\s*\(\s*Ok\s*\([^;{}]*\)\s*\)\s*;\s*\}", code)
    if not done or done.start() < call:
        return None
    # Only shorten a loop between its top-level branches. The first
    # closing brace after a yield can belong to a guard inside one.
    blocks: list[bool] = []
    end = 0
    for token in re.compile(r"\bloop\s*\{|[{}]").finditer(code, start):
        if token[0] != "}":
            blocks.append(token[0].startswith("loop"))
        elif blocks:
            blocks.pop()
            if (
                token.end() >= done.end()
                and blocks
                and blocks[-1]
                and not re.match(r"\s*else\b", code[token.end() :])
            ):
                end = token.end()
                break
    if not end:
        # Outside a loop every remaining branch can determine this call.
        tail = re.search(r"\n[ \t]*None\s*\}\s*$", code)
        if not tail or tail.start() < done.end():
            return None
        end = tail.start()
    return (
        method.start_line + code.count("\n", 0, first),
        method.start_line + code.count("\n", 0, end),
    )


def _setup(header: re.Match[str], result: re.Match[str], fields: dict[str, str]) -> int:
    """Include the first returned field's initializer, skipping any local functions."""
    # A field can take a differently named local, including through a conversion.
    inputs = fields.keys() | set(re.findall(r"\w+", result[2]))
    depth = 0
    for token in re.finditer(r"[{}]|\blet\s+([^;=]+)(?=[;=])", header.string[: result.start()]):
        if token[0] == "{":
            depth += 1
        elif token[0] == "}":
            depth -= 1
        elif depth == 1 and inputs.intersection(re.findall(r"\w+", token[1])):
            return token.start()
    return result.start()


def _outcomes(before_setup: str, first: int) -> set[int]:
    """Keep the enclosing condition of each early return and fallible expression."""
    depth = 0
    start = 0
    keep: set[int] = set()
    # Split only at outer semicolons and the ends of local functions.
    # An if or match may guard a return several blocks below it.
    for token in re.finditer(r"[(){}\[\];]|\Z", before_setup):
        char = token[0]
        if char and char in "([{":
            depth += 1
        elif char and char in ")]}":
            depth -= 1
        if depth or (
            char not in {"", ";"}
            and not (char == "}" and _LOCAL_FN.match(before_setup, start, token.end()))
        ):
            continue
        statement = before_setup[start : token.end()]
        end = first + statement.count("\n")
        if _EXIT.search(statement):
            line = first + statement[: len(statement) - len(statement.lstrip())].count("\n")
            keep.update(range(line, end + 1))
        first, start = end, token.end()
    return keep


def _code_lines(unit: CodeUnit) -> frozenset[int]:
    """Keep physical code lines and omit standalone comments from a numbered preview."""
    # A blank line or a leading // inside a multiline literal is part of the value.
    code = _INERT.sub(
        lambda m: "" if m[0].startswith("//") else "x\n" * m[0].count("\n") + "x",
        _source(unit),
    )
    if code.count("\n") != unit.end_line - unit.start_line:
        return frozenset()
    return frozenset(n for n, line in enumerate(code.split("\n"), unit.start_line) if line.strip())


def _builder_window(
    unit: CodeUnit,
    header: re.Match[str],
    result: re.Match[str],
    fields: dict[str, str],
    configured: bool,
) -> ResultWindow:
    code = header.string
    setup = _setup(header, result, fields)
    start = unit.start_line + code.count("\n", 0, setup)
    if not _EXIT.search(code, header.end(), result.start()):
        output = unit.start_line + code.count("\n", 0, result.start())
        if configured and start < output:
            return BuilderWindow(start, output, unit.end_line)
        return start, unit.end_line
    first = unit.start_line + code.count("\n", 0, header.end())
    keep = _outcomes(code[header.end() : setup], first)
    keep.update(range(start, unit.end_line + 1))
    if configured and len(keep) < unit.end_line - min(keep) + 1:
        return _code_lines(unit).intersection(keep)
    return min(keep), unit.end_line


def iterator_evidence(
    ranked: list[CodeUnit],
    hidden: list[CodeUnit],
    factory: str,
    options: frozenset[str],
    *,
    option_type: str,
) -> IteratorEvidence | None:
    """Follow one local factory to a concrete Iterator implementation."""
    if not ranked or len(ranked) + len(hidden) > 3 * _POOL or bool(options) != bool(option_type):
        return None
    entry = ranked[0]
    hits = ranked + hidden
    pool = _Pool(entry, hits)
    if (
        any(u.namespace or not u.unit_id for u in hits)
        or not re.fullmatch(r"[a-z_]\w*", factory)
        or pool.one(factory) is not entry
        or not _unique_name(hits, entry, factory)
        or not (header := _factory(entry))
        or header["input"] != "&str"
        or (header["options"] or "") != option_type
    ):
        return None
    owner = header["owner"]
    if not (fields := _types(_struct(pool, owner, entry.path))) or not (
        iterator := _iterator(pool, owner, entry.path)
    ):
        return None
    method, code = iterator
    windows: dict[str, ResultWindow] = {}
    builder = entry
    members = [entry, method]
    if not options and (forward := _forwarded(pool, entry, header)):
        builder, header = forward
        members.append(builder)
        windows[entry.unit_id] = (entry.start_line, entry.end_line)

    source = header.string
    result = _CONSTRUCTION.search(source)
    if (
        not result
        or result[1] != owner
        or not source[: result.start()].rstrip().endswith(("{", ";", "}"))
    ):
        return None
    windows[builder.unit_id] = _builder_window(builder, header, result, fields, bool(options))
    if typ := header["options"]:
        field = header["field"]
        earlier = source[header.end() : result.start()]
        # A different return can also initialize the field. Other mentions
        # can bind a new value in a pattern, even in a nested struct.
        before_return = re.sub(rf"\breturn\s+Ok\s*\(\s*{owner}\s*\{{[^{{}};]*\}}\s*\)", "", earlier)
        if (
            fields.get(field) != typ
            or not re.search(rf"(?:^|,)\s*{field}\s*(?:,|$)", result[2])
            or re.search(rf"\b{field}\b", before_return)
        ):
            return None
        if options:
            rules = _struct(pool, typ, entry.path)
            if not options.issubset(re.findall(r"\bpub\s+(\w+)\s*:\s*bool\b", rules)):
                return None
            if not (read := _option_reader(pool, method, code, field, fields, options)):
                return None
            helper, call = read
            members.insert(1, helper)
            if prefix := _prefix(method, code, call):
                windows[method.unit_id] = prefix
            if isinstance(windows[builder.unit_id], frozenset) and (lines := _code_lines(helper)):
                windows[helper.unit_id] = lines

    spans = sorted((u.start_line, u.end_line) for u in members)
    if any(b[0] <= a[1] for a, b in zip(spans, spans[1:], strict=False)):
        return None
    if selected := _selection(ranked, hidden, members):
        return IteratorEvidence(selected.selected, windows)
    return None

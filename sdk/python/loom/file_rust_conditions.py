"""Locate an operation controlled by the absence of an optional value or a second item."""

from __future__ import annotations

import re
from collections.abc import Callable, Iterator, Mapping
from typing import TYPE_CHECKING

from loom.file_intent import _COMMAND, _REPORT_REQUEST, _REPORT_START, location_request
from loom.file_rust import _code, _steps, ok_value
from loom.file_rust_reports import _SCOPE, _arm, _library, _unary_call
from loom.file_selection import _EXCLUSION, _OTHER_INTENT, _root
from loom.file_stage_links import (
    _BUDGET,
    _LIB,
    _available,
    _conditional,
    _items,
    _parser,
    _text,
    _verified,
)

if TYPE_CHECKING:
    from tree_sitter import Node

    from loom.file_catalog import FileCatalog

_ROLE = r"(?:which|what) (?:function|method|file|check|code)"
_RENDERER = r"where does (?:the )?(?:formatter|renderer|printer)"
_CALLBACK = r"(?:(?:the|my|our|this) )?(?:(?:error|failure|fault) )?(?:callback|closure|factory)"
_SUPPLY = re.compile(
    r"(?:(?:when|for|with) (?:[a-z]+ ){0,6}[a-z]+,? )?"
    rf"(?:i|we) (?P<verb>pass|supply|provide) (?:an? )?{_CALLBACK}"
    r"(?: (?:for|to|that) (?:[a-z]+ ){0,5}[a-z]+)?"
)
_CALL = re.compile(
    rf"(?:(?:where (?:can (?:i|we) (?:confirm|verify|check|see) (?:that )?|is )?)"
    rf"(?:it|{_CALLBACK}) (?:is )?(?:runs?|called|invoked|evaluated|executed)|"
    rf"{_ROLE} (?:calls|runs|invokes|evaluates|executes) (?:it|{_CALLBACK})) "
    r"only (?:if|when) (?:the |an? )?(?:optional )?(?:value|option|result|input) "
    r"(?:is )?(?:none|absent|empty|missing)$"
)
_NUMBER_REPORT = re.compile(
    r"(?:[a-z]+ ){2,4}(?P<verb>shows?|prints?|displays?|includes?|adds?|writes?) "
    r"(?:a |the )?number (?:for|beside|on|next to) (?:each|every) (?P<item>[a-z]+)"
    r"(?: for [a-z]+(?: [a-z]+){0,2})?,? but (?:leaves? )?(?:a |the )?"
    r"(?:single|lone|one) (?P=item) (?:is )?unnumbered"
)
_DISPLAY = re.compile(
    rf"(?:{_RENDERER}|{_ROLE}) (?:decides?|determines?|checks?) (?:when|whether) to "
    r"(?:print|display|include|add|show|emit|render|write) (?:the |those |these )?numbers?"
)
_PLURAL = re.compile(
    rf"(?:{_RENDERER}|{_ROLE}) numbers? ([a-z]+) only (?:if|when) (?:there (?:are|is) )?"
    r"(?:multiple|several|more than one) ([a-z]+)(?: in the output)?"
)


def _background(observation: re.Match[str]) -> bool:
    report = observation.string
    if _SCOPE.search(report) or not _REPORT_START.match(re.sub(r"^(?:for|when|with) ", "", report)):
        return False
    # Only the observation's own verb can double as a command.
    rest = report[: observation.start("verb")] + report[observation.end("verb") :]
    return not (
        _COMMAND.search(rest)
        or _REPORT_REQUEST.search(rest)
        or re.search(r"\b(?:should|could|must|would|please|also|instead)\b", rest)
    )


def request(catalog: FileCatalog, query: str) -> str | None:
    if not _library(catalog) or not (ask := location_request(query)):
        return None
    report, action = ask.report.lower(), ask.action.lower()
    text = report + " " + action
    if (
        not re.fullmatch(r"[a-zA-Z ,]+", text)
        or _EXCLUSION.search(text)
        or _OTHER_INTENT.search(text)
        or re.search(
            r"\b(?:and|or|then|not|no|never|before|after|unless|caller)\b",
            text,
        )
        or re.search(
            "[A-Z]", re.sub(r"\b(?:I|Option|None)\b", "", ask.report[1:] + " " + ask.action[1:])
        )
    ):
        return None
    if _CALL.fullmatch(action):
        if (
            re.search(r"\boption(?:al)?\b", text)
            and re.search(r"\b(?:error|failure|fault)\b", text)
            and (
                (not report and re.search(rf"\b{_CALLBACK}\b", action))
                or ((supply := _SUPPLY.fullmatch(report)) and _background(supply))
            )
        ):
            return "missing"
        return None
    if not report:
        m = _PLURAL.fullmatch(action)
        return "number:" + _root(m[1]) if m and _root(m[1]) == _root(m[2]) else None
    observation = _NUMBER_REPORT.fullmatch(report)
    if not observation or not _background(observation) or not _DISPLAY.fullmatch(action):
        return None
    return ("debug:" if re.search(r"\bdebug\b", report) else "number:") + _root(observation["item"])


def can_check(catalog: FileCatalog, query: str) -> bool:
    return bool(request(catalog, query) and _parser() is not None)


def _standard_type(module: str, name: str) -> str:
    return rf"(?:(?:::)?(?:(?:std|core)::)?{module}::)?{name}"


_ONCE = _standard_type("ops", "FnOnce")
_OPTION = re.compile(_standard_type("option", "Option") + r"<\w+>")
_DEBUG = re.compile(_standard_type("fmt", "Debug"))
_FORMATTER = re.compile(_standard_type("fmt", "Formatter") + r"(?:<'\w+>)?")
_INACTIVE = re.compile(
    r"#\s*\[\s*(?:(?:allow|warn|deny|forbid|expect)\s*\(|"
    r"(?:track_caller|inline|must_use|cold|doc|deprecated)\s*(?:\]|=|\())"
)


def _declarations(parent: Node) -> Iterator[Node]:
    # Trust only known inert attribute names and their delimiters. Other attributes
    # on the same declaration can still suppress or redirect it.
    prefixes = {
        attr[0]
        for node in parent.named_children
        if node.type == "attribute_item" and (attr := _INACTIVE.match(_text(node)))
    }
    return _items(parent, trusted=tuple(prefixes))


def _calls(node: Node, name: str) -> bool:
    return (
        node.type == "call_expression"
        and _text(node.child_by_field_name("function")) == name
        and not _steps(node.child_by_field_name("arguments"))
    )


def _lazy(fn: Node, steps: list[Node]) -> bool:
    if len(steps) != 1 or steps[0].type != "match_expression":
        return False
    match = steps[0]
    params = _steps(fn.child_by_field_name("parameters"))
    if (
        len(params) != 2
        or _text(params[0]) != "self"
        or _text(match.child_by_field_name("value")) != "self"
        or not (pattern := params[1].child_by_field_name("pattern"))
        or pattern.type != "identifier"
        or not (ty := params[1].child_by_field_name("type"))
        or ty.type != "type_identifier"
    ):
        return False
    name, kind = _text(pattern), _text(ty)
    if not any(
        re.match(rf"{kind}\s*:\s*{_ONCE}\s*\(\s*\)\s*->\s*\w+", _text(bound))
        for clause in fn.named_children
        if clause.type in {"type_parameters", "where_clause"}
        for bound in _items(clause, trusted=())
    ):
        return False
    arms = _steps(match.child_by_field_name("body"))
    # An attribute can compile out either arm. Require just a pattern and value.
    if len(arms) != 2 or any(arm.type != "match_arm" or len(_steps(arm)) != 2 for arm in arms):
        return False
    if _text(arms[0].child_by_field_name("pattern")) == "None":
        arms.reverse()
    success, missing = arms
    if (
        not (result := success.child_by_field_name("value"))
        or not (item := ok_value(result))
        or item.type != "identifier"
        or not re.fullmatch(
            rf"Some\s*\(\s*{_text(item)}\s*\)", _text(success.child_by_field_name("pattern"))
        )
    ):
        return False
    if _text(missing.child_by_field_name("pattern")) != "None":
        return False
    error = _unary_call(missing.child_by_field_name("value"))
    if not error or error[0] != "Err":
        return False
    # The callback must be evaluated directly or as the first constructor argument.
    value = error[1]
    if _calls(value, name):
        return True
    constructor = value.child_by_field_name("function")
    args = _steps(value.child_by_field_name("arguments"))
    return bool(
        value.type == "call_expression"
        and constructor
        and constructor.type in {"identifier", "scoped_identifier"}
        and re.fullmatch(r"\w+(?:::\w+)*", _text(constructor))
        and _text(constructor) != name
        and len(args) in (1, 2)
        and _calls(args[0], name)
        and (
            len(args) == 1
            or (args[1].type == "macro_invocation" and re.fullmatch(r"\w+!\(\)", _text(args[1])))
        )
    )


def _writes_number(loop: Node, flag: str, stream: str) -> bool:
    parts = re.fullmatch(r"\((\w+),\s*(\w+)\)", _text(loop.child_by_field_name("pattern")))
    if not parts:
        return False
    index, item = parts.groups()
    steps = _steps(loop.child_by_field_name("body"))
    if steps and re.fullmatch(rf"writeln!\(\s*{stream}\s*\)\?", _text(steps[0])):
        steps.pop(0)
    if len(steps) != 2 or steps[0].type != "let_declaration":
        return False
    binding, write = steps
    writer = _text(binding.child_by_field_name("pattern"))
    value = binding.child_by_field_name("value")
    if (
        not value
        or value.type != "struct_expression"
        or not writer.isidentifier()
        or len({flag, index, item, stream, writer}) != 5
        or not re.fullmatch(rf'write!\(\s*{writer}\s*,\s*"{{}}"\s*,\s*{item}\s*\)\?', _text(write))
    ):
        return False
    # A conditional field can be absent at compile time. Another initializer
    # can exit before the write, so account for the entire struct literal.
    names: set[str] = set()
    numbered = connected = False
    for field in _steps(value.child_by_field_name("body")):
        name = _text(field.child_by_field_name("field")).removeprefix("r#")
        init = field.child_by_field_name("value")
        if (
            field.type != "field_initializer"
            or len(_steps(field)) != 2
            or not init
            or not name
            or name in names
        ):
            return False
        names.add(name)
        if name in {"index", "number", "position", "ordinal"}:
            if (
                numbered
                or init.type != "if_expression"
                or _text(init.child_by_field_name("condition")) != flag
                or not (selected := _unary_call(_arm(init, "consequence")))
                or selected[0] != "Some"
                or _text(selected[1]) != index
                or _text(_arm(init, "alternative")) != "None"
            ):
                return False
            numbered = True
        elif _text(init) == stream and not connected:
            connected = True
        elif init.type != "boolean_literal":
            return False
    return connected and numbered


def _heading(step: Node, stream: str) -> bool:
    return bool(
        re.fullmatch(
            rf'write!\(\s*{stream}\s*,\s*"[^"]*"(?:\s*,\s*(?!return\b|yield\b)\w+)?\s*\)\?',
            _text(step),
        )
    )


def _formatter(fn: Node) -> str:
    params = _steps(fn.child_by_field_name("parameters"))
    if len(params) != 2 or any(
        param.type not in {"parameter", "self_parameter"}
        or any(n.type == "attribute_item" for n in param.named_children)
        for param in params
    ):
        return ""
    receiver, output = params
    stream = _text(output.child_by_field_name("pattern"))
    ty = output.child_by_field_name("type")
    if (
        not stream.isidentifier()
        or stream == _text(receiver.child_by_field_name("pattern"))
        or not ty
        or ty.type != "reference_type"
        or not any(n.type == "mutable_specifier" for n in ty.named_children)
        or not _FORMATTER.fullmatch(_code(ty.child_by_field_name("type")))
    ):
        return ""
    return stream


def _direct_binding(step: Node, stream: str) -> bool:
    # Only a direct conversion can precede the loop. A nested try can exit first.
    binding = _text(step.child_by_field_name("pattern"))
    value = step.child_by_field_name("value")
    if (
        step.type != "let_declaration"
        or not value
        or not binding.isidentifier()
        or binding == stream
    ):
        return False
    if value.type == "unsafe_block":
        blocks = _steps(value)
        if len(blocks) != 1 or blocks[0].type != "block":
            return False
        body = _steps(blocks[0])
        if len(body) != 1:
            return False
        value = body[0]
    call = _unary_call(value)
    return bool(call and call[1].type in {"identifier", "self"})


def _numbered(fn: Node, steps: list[Node]) -> str:
    if not (stream := _formatter(fn)):
        return ""
    for step in steps:
        if step.type != "if_expression":
            if not (_heading(step, stream) or _direct_binding(step, stream)):
                return ""
            continue
        cond = _text(step.child_by_field_name("condition"))
        head = re.fullmatch(r"let\s+Some\((\w+)\)\s*=\s*\w+\.(\w+)\(\)", cond)
        if not head:
            if cond != f"{stream}.alternate()" or step.child_by_field_name("alternative"):
                return ""
            continue
        # The presence of a successor must be tested on the first item itself.
        item, next_method = head.groups()
        body = _steps(step.child_by_field_name("consequence"))
        if body and _heading(body[0], stream):
            body.pop(0)
        if len(body) != 2 or body[0].type != "let_declaration" or body[1].type != "for_expression":
            return ""
        guard, loop = body
        flag = _text(guard.child_by_field_name("pattern"))
        if (
            flag.isidentifier()
            and item not in {flag, stream}
            and _text(guard.child_by_field_name("value")) == f"{item}.{next_method}().is_some()"
            and re.fullmatch(
                rf"\w+(?:::\w+)*\(\s*{item}\s*\)\.enumerate\(\)",
                _text(loop.child_by_field_name("value")),
            )
            and _writes_number(loop, flag, stream)
        ):
            return _root(item)
        return ""
    return ""


def _conditions(root: Node) -> Iterator[tuple[str, str, Node]]:
    for impl in _declarations(root):
        if (
            impl.type != "impl_item"
            or not (body := impl.child_by_field_name("body"))
            or _conditional(body)
        ):
            continue
        ty = _code(impl.child_by_field_name("type"))
        owner = ty.partition("<")[0].rsplit("::", 1)[-1]
        for fn in _declarations(body):
            if fn.type != "function_item":
                continue
            steps = _steps(fn.child_by_field_name("body"))
            if _OPTION.fullmatch(ty) and _lazy(fn, steps):
                yield "missing", owner, fn
            if item := _numbered(fn, steps):
                yield "number:" + item, owner, fn
                if "debug" in _text(fn.child_by_field_name("name")).split("_") or _DEBUG.fullmatch(
                    _code(impl.child_by_field_name("trait"))
                ):
                    yield "debug:" + item, owner, fn


def _modules(library: Node, sources: Mapping[str, str]) -> list[tuple[str, str, Node]]:
    """Bind each direct module once. Inline bodies already count toward the root budget."""
    if not (parser := _parser()):
        return []
    modules = [(_LIB, "crate::", library)]
    names: set[str] = set()
    remaining = _BUDGET - library.end_byte
    for item in _declarations(library):
        if item.type != "mod_item":
            continue
        name = _text(item.child_by_field_name("name"))
        if not name.isidentifier() or name in names:
            return []
        names.add(name)
        scope = f"crate::{name}::"
        if body := item.child_by_field_name("body"):
            if not _conditional(body) and name not in {"test", "tests"}:
                modules.append((_LIB, scope, body))
            continue
        paths = {f"src/{name}.rs", f"src/{name}/mod.rs"} & sources.keys()
        if not paths:
            continue
        if len(paths) != 1 or _LIB in paths:
            return []
        path = paths.pop()
        source = sources[path]
        if (
            "None" not in source
            or "Some" not in source
            or not ("FnOnce" in source or "enumerate" in source)
        ):
            continue
        data = source.encode()
        remaining -= len(data)
        if remaining < 0:
            return []
        root = parser.parse(data).root_node
        if not _available(root):
            return []
        modules.append((path, scope, root))
    return modules


def sites(
    catalog: FileCatalog,
    library: Node | None,
    sources: Mapping[str, str],
    digest: Callable[[str], bytes],
) -> dict[bytes, str | None]:
    if not library or not _available(library):
        return {}
    result: dict[bytes, str | None] = {}
    for path, scope, root in _modules(library, sources):
        for key, owner, fn in _conditions(root):
            name = _text(fn.child_by_field_name("name"))
            rows = [
                r
                for r in catalog._owners.get(name, ())
                if r.qualified == scope + owner + "::" + name
            ]
            token = digest(key)
            result[token] = (
                path
                if token not in result and len(rows) == 1 and _verified(fn, rows[0], path)
                else None
            )
    return result

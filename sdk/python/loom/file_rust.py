"""Identify a decimal overflow check by its accumulator, error and success paths."""

from __future__ import annotations

import re
from collections.abc import Callable, Mapping
from typing import TYPE_CHECKING

from loom.file_intent import sentences
from loom.file_selection import _locations
from loom.file_stage_links import ModuleLoader, _constant_branch, _parser, _text, rust_package

if TYPE_CHECKING:
    from tree_sitter import Node

    from loom.file_catalog import FileCatalog

_WIDTH = r"u(?:8|16|32|64|128|size)"
_CANNOT = r"(?:cannot|can't|won't|doesn't|does not|will not)"
# A negative applies only to a representation or fit, never to the parser's action.
_FAILURE = re.compile(
    rf"\b(?:overflow(?:s|ing)?\b|{_WIDTH} {_CANNOT} (?:hold|represent)\b|"
    rf"(?:(?:too (?:large|big) to|{_CANNOT}) (?:fit (?:in|into)|be represented (?:in|by))|"
    r"exceeds? (?:what |the (?:capacity|range) of )?|too large for |"
    rf"(?:larger|greater|bigger) than )(?= *(?:an? |the )?{_WIDTH}\b))"
)
_LOCATION = re.compile(
    r"\b(?:where|(?:which|what) (?:parser )?(?:function|check|line|file|method))\b"
)
_CHECK = re.compile(
    r"\b(?:reject(?:s|ed)?|detect(?:s|ed)?|catch(?:es)?|caught|check(?:s|ed)?|report(?:s|ed)?)\b"
)
_DIGITS = re.compile(
    r"\b(?:contains? (?:only )?|consists? (?:entirely |only )?of )"
    r"(?=(?:valid )?(?:decimal )?digits\b)"
)
_TOO_LONG = re.compile(
    r"\b(?:it(?:'s| is) )?(?:very )?long,? (?:and|so) "
    r"(?:parsing (?:fails|failed)|it (?:fails|failed) to parse)\b"
)
_WORDS = frozenset(
    """a all an are as at be but can decimal digit digits does during fail fails failed for from
    hold i i'm in input into is it long made my number of only parse parsed parser parsing
    represent string strings that the this to too valid value values very when while""".split()
)


def _number(query: str) -> tuple[str, tuple[str, ...]] | None:
    parts = sentences(query)
    if not parts or len(parts) > 2:
        return None
    # Keep explicit names even when their lowercase spelling is common prose.
    clauses = []
    for part in parts:
        action = re.sub(
            rf"\b((?:exceeds?|greater than|larger than) {_WIDTH})::MAX\b", r"\1", part.action
        )
        prose = re.sub(r"^(?:A|An|My|The|I|Where|When|Which|What)\b", "", action)
        if re.search("[A-Z]", prose) or not re.fullmatch(r"[a-zA-Z0-9 ,']+", action):
            return None
        if part.asked and not _LOCATION.search(part.lower):
            return None
        clauses.append(action.lower())
    text = " ".join(clauses)
    widths = re.findall(rf"\b{_WIDTH}\b", text)
    if (
        len(widths) != 1
        or len(_LOCATION.findall(text)) != 1
        or not any(_LOCATION.search(p.lower) and _CHECK.search(p.lower) for p in parts)
        or not any(p.has("parser", "parse", "parsing", "parsed") for p in parts)
        or not re.search(
            r"\b(?:digits|digit string|decimal (?:number|values?|input|strings?))\b", text
        )
        or re.search(r"\bnumber\s+of\b", text)
        or re.search(r"\bfail(?:s|ed)? to (?!parse\b)", text)
        or not _FAILURE.search(text)
    ):
        return None
    # An unsupported qualifier cannot disappear just because a parser exists.
    remaining = _CHECK.sub("", _LOCATION.sub("", _FAILURE.sub("", text)))
    remaining = _DIGITS.sub("", remaining)
    remaining = _TOO_LONG.sub("", remaining)
    if re.search(
        r"\b(?:and|or|not|never|without|no|before|after|underflow|except|instead)\b", remaining
    ):
        return None
    words = remaining.replace(",", " ").split()
    context = tuple(w for w in words if w not in _WORDS and w != widths[0])
    if len(context) == 1:
        # A lone field must be the subject of the digit report. Other isolated
        # words can be qualifiers on the parser or the operation instead.
        if not context[0].isalpha() or not any(
            (claim := _DIGITS.search(clause))
            and clause[: claim.start()].split()
            in ([context[0]], ["my", context[0]], ["the", context[0]])
            for clause in clauses
        ):
            return None
    elif context:
        if len(context) != 2 or not all(w.isalpha() for w in context):
            return None
        field, owner = context
        if re.search(rf"\b{field} of (?:an? |the )?{owner}\b", text):
            context = field, "of", owner
        elif f"{field} {owner}" not in text:
            return None
    return widths[0], context


def can_check_integer(catalog: FileCatalog, query: str) -> bool:
    return bool(rust_package(catalog) and _number(query) and _parser() is not None)


def overflow_paths(
    query: str, sites: Mapping[bytes, str], digest: Callable[[str], bytes]
) -> tuple[str, ...] | None:
    if not (request := _number(query)):
        return None
    width, context = request
    path = sites.get(digest(" ".join((width, *context))))
    return _locations(query, (path,)) if path else ()


def _code(node: Node | None) -> str:
    return re.sub(r"\s+", "", _text(node))


def _steps(node: Node | None) -> list[Node]:
    if not node:
        return []
    return [
        n.named_children[0] if n.type == "expression_statement" else n
        for n in node.named_children
        if not n.is_extra
    ]


def _checked_step(step: Node, acc: str, digit: str, width: str) -> bool:
    """Both operations must be checked, with the sum back in the same accumulator."""
    operand = rf"(?:\({digit}-b'0'\)as{width}|{width}::from\({digit}-b'0'\))"
    value = (
        rf"{acc}\.checked_mul\(10\)\.and_then\(\|(?!{digit}\|)(\w+)\|\1\.checked_add\({operand}\)\)"
    )
    if step.type == "assignment_expression":
        return bool(re.fullmatch(rf"{acc}={value}\.ok_or\(\w+(?:::\w+)*\)\?", _code(step)))
    if step.type != "match_expression" or not re.fullmatch(
        value, _code(step.child_by_field_name("value"))
    ):
        return False
    arms = _steps(step.child_by_field_name("body"))
    if len(arms) != 2:
        return False
    success, error = arms
    failed = error.child_by_field_name("value")
    return bool(
        re.fullmatch(rf"Some\((?!{acc}\))(\w+)\)=>{acc}=\1,?", _code(success))
        and _code(error.child_by_field_name("pattern")) == "None"
        and failed
        and failed.type == "return_expression"
        and re.fullmatch(r"returnErr\([\w:(),]+\)", _code(failed))
    )


def _loop_input(loop: Node, source: str, counter: str) -> str:
    if loop.type == "for_expression" and not counter:
        if _code(loop.child_by_field_name("value")) == source + ".bytes()":
            return _text(loop.child_by_field_name("pattern"))
    if loop.type == "while_expression" and counter:
        cond = _code(loop.child_by_field_name("condition"))
        if match := re.fullmatch(
            rf"letSome\(&(\w+)\)={source}\.as_bytes\(\)\.get\({counter}\)", cond
        ):
            return match[1]
    return ""


def _loop(loop: Node, source: str, counter: str, acc: str, width: str, *, prefix: bool) -> bool:
    digit = _loop_input(loop, source, counter)
    if not digit.isidentifier() or digit in {source, counter, acc}:
        return False
    steps = _steps(loop.child_by_field_name("body"))
    if len(steps) < 2 or steps[0].type != "if_expression":
        return False
    guard = _code(steps.pop(0))
    if guard != f"if{digit}<b'0'||{digit}>b'9'{{break;}}":
        # A prefix reader must stop at the delimiter and return it in the tail.
        if prefix or not re.fullmatch(
            rf"if!{digit}\.is_ascii_digit\(\)\{{returnErr\([\w:(),]+\);\}}", guard
        ):
            return False
    if counter:
        if _code(steps.pop()) != counter + "+=1":
            return False
        if (
            len(steps) == 2
            and steps[0].type == "if_expression"
            and re.fullmatch(
                rf"if{acc}==0&&{counter}>0\{{returnErr\([\w:(),]+\);\}}", _code(steps[0])
            )
        ):
            steps.pop(0)
    return len(steps) == 1 and _checked_step(steps[0], acc, digit, width)


def _decimal(func: Node, *, prefix: bool = False) -> str:
    params = _steps(func.child_by_field_name("parameters"))
    body = _steps(func.child_by_field_name("body"))
    if not params or not 3 <= len(body) <= 4 or params[0].type != "parameter":
        return ""
    source = _text(params[0].child_by_field_name("pattern"))
    if not source.isidentifier() or _code(params[0].child_by_field_name("type")) != "&str":
        return ""
    counter = ""
    if len(body) == 4:
        first = body.pop(0)
        if first.type != "let_declaration" or not (
            count := re.fullmatch(r"letmut(\w+)=0;", _code(first))
        ):
            return ""
        counter = count[1]
    init, loop, done = body
    pattern = rf"letmut(\w+)(?::{_WIDTH})?=0(?:{_WIDTH})?;"
    if (
        init.type != "let_declaration"
        or init.named_children[0].type != "mutable_specifier"
        or not (match := re.fullmatch(pattern, _code(init)))
    ):
        return ""
    acc = match[1]
    widths = set(re.findall(rf"(?:^letmut\w+:|=0)({_WIDTH})", _code(init)))
    if len(widths) != 1 or acc in (source, counter) or source == counter:
        return ""
    width = widths.pop()
    result = _code(func.child_by_field_name("return_type"))
    if counter:
        if not result.startswith(f"Result<({width},&str),") or done.type != "if_expression":
            return ""
        if (
            _code(done.child_by_field_name("condition")) != counter + ">0"
            or _code(done.child_by_field_name("consequence"))
            != f"{{Ok(({acc},&{source}[{counter}..]))}}"
        ):
            return ""
    elif prefix or not result.startswith(f"Result<{width},") or _code(done) != f"Ok({acc})":
        return ""
    return width if _loop(loop, source, counter, acc, width, prefix=prefix) else ""


def _may_exit(step: Node) -> bool:
    """Check the straight-line prefix of an initializer, including nested blocks."""
    stack = [step]
    while stack:
        node = stack.pop()
        if node.type in (
            "return_expression",
            "loop_expression",
            "macro_invocation",
            "match_expression",
        ):
            return True
        if node.type == "if_expression":
            if _constant_branch(node):
                return True
            # A conditional failure in an ordinary input check need not exit.
            if condition := node.child_by_field_name("condition"):
                stack.append(condition)
        else:
            stack.extend(node.named_children)
    return False


def ok_value(result: Node) -> Node | None:
    """Return the sole argument of a direct success constructor."""
    if result.type != "call_expression" or _text(result.child_by_field_name("function")) != "Ok":
        return None
    args = _steps(result.child_by_field_name("arguments"))
    return args[0] if len(args) == 1 else None


def _returns_field(steps: list[Node], owner: str, field: str) -> bool:
    """The parsed value must still be in scope at the final construction."""
    if not field.isidentifier():
        return False
    for step in steps[1:-1]:
        if step.type not in (
            "let_declaration",
            "assignment_expression",
            "if_expression",
        ) or _may_exit(step):
            return False
        if step.type == "let_declaration" and re.search(
            rf"\b{field}\b", _text(step.child_by_field_name("pattern"))
        ):
            return False
    literal = ok_value(steps[-1])
    if (
        not literal
        or literal.type != "struct_expression"
        or _text(literal.child_by_field_name("name")) != owner
    ):
        return False
    fields = _steps(literal.child_by_field_name("body"))
    return any(
        item.type == "shorthand_field_initializer" and _text(item) == field for item in fields
    )


def _input_field(node: Node, name: str, owner: str) -> str:
    """A named field must come from this call on the caller's input."""
    impl = node.parent.parent if node.parent else None
    if not impl or _text(impl.child_by_field_name("trait")) != "FromStr":
        return ""
    params = _steps(node.child_by_field_name("parameters"))
    if len(params) != 1 or not (arg := re.fullmatch(r"(\w+):&str", _code(params[0]))):
        return ""
    source = arg[1]
    if source == name:
        return ""
    steps = _steps(node.child_by_field_name("body"))
    if not steps:
        return ""
    # Permit an empty-input guard and a position discriminator before the read.
    if steps[0].type == "if_expression" and re.fullmatch(
        rf"if{source}\.is_empty\(\)\{{returnErr\([\w:(),]+\);\}}", _code(steps[0])
    ):
        steps.pop(0)
    if steps and (position := re.fullmatch(r"letmut(\w+)=\w+::\w+;", _code(steps[0]))):
        if position[1] in (source, name):
            return ""
        steps.pop(0)
    if (
        len(steps) < 2
        or steps[0].type != "let_declaration"
        or any(n.type == "mutable_specifier" for n in steps[0].named_children)
    ):
        return ""
    pattern = _code(steps[0].child_by_field_name("pattern"))
    call = steps[0].child_by_field_name("value")
    if (
        not call
        or call.type != "try_expression"
        or not re.fullmatch(rf"{name}\({source}(?:,(?:\w+::)?\w+)?\)\?", _code(call))
    ):
        return ""
    # Require the same shorthand field in the returned literal.
    found = re.fullmatch(r"\((\w+),\w+\)", pattern)
    field = found[1] if found else pattern
    return field if _returns_field(steps, owner, field) else ""


def overflow_sites(
    load: ModuleLoader | None, sources: Mapping[str, str], digest: Callable[[str], bytes]
) -> dict[bytes, str]:
    """Require a unique decimal accumulator. Unverified competitors also count."""
    if not load:
        return {}
    candidates = [(p, s.count("checked_mul")) for p, s in sources.items() if "checked_mul" in s]
    if len(candidates) != 1 or candidates[0][1] != 1:
        return {}
    path = candidates[0][0]
    if not (match := re.fullmatch(r"src/(\w+)\.rs", path)) or not (root := load("lib")):
        return {}
    if match[1] != "lib" and match[1] not in root.children:
        return {}
    mod = load(match[1])
    if not mod:
        return {}
    for name, func in mod.functions.items():
        if (
            "::" in name
            or func.end_byte - func.start_byte > 8192
            or "checked_mul" not in _text(func)
            or not (width := _decimal(func))
        ):
            continue
        result = {digest(width): path}
        for key, node in mod.functions.items():
            owner, _, method = key.partition("::")
            if method != "from_str" or node.end_byte - node.start_byte > 8192:
                continue
            if owner not in mod.types and not (
                mod.imports.get(owner) == "crate::" and owner in root.types
            ):
                continue
            if field := _input_field(node, name, owner):
                result[digest(f"{width} {field}")] = path
                result[digest(f"{width} {owner.lower()} {field}")] = path
                result[digest(f"{width} {field} {owner.lower()}")] = path
                result[digest(f"{width} {field} of {owner.lower()}")] = path
        return result
    return {}

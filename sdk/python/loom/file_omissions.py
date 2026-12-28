"""Recognize a parsed suffix checked in a block and absent from the success value."""

from __future__ import annotations

import re
from collections.abc import Callable, Mapping
from typing import TYPE_CHECKING, NamedTuple

from loom.file_intent import sentences
from loom.file_rust import _code, _may_exit, _steps, ok_value
from loom.file_selection import _locations
from loom.file_stage_links import ModuleLoader, _Module, _parser, _text, rust_package

if TYPE_CHECKING:
    from tree_sitter import Node

    from loom.file_catalog import FileCatalog


class _Request(NamedTuple):
    owner: str
    value: str
    description: str
    questions: tuple[str, ...]


_LOCATION = re.compile(
    r"^(?:(?:(?:point out|show|identify) )?where (?:(?:does|is|are) )?|"
    r"(?:which|what) (?:function|method|code|line) )"
)
_OWNER = r"(?:(?:the|an?|my|our) )?(?:returned |resulting )?([a-z]+)"
_SUFFIX = r"(?:(?:(?:the|that|an?) )?(?:valid )?(?:([a-z]+) )?suffix|it)"
_RESULT = ("result", "value", "object")
_SUCCESS = r"(?:successfully|correctly|fine)"
_ACCEPTS = re.compile(
    rf"{_OWNER} (parses (?:{_SUCCESS} )?)?with {_SUFFIX}( parses(?: {_SUCCESS})?)?"
)
_CONTRAST = re.compile(
    rf"(?:how|why) (?:can|does|could|would) {_OWNER} parse (?:{_SUCCESS} )?with {_SUFFIX}"
    r",? (?:but|yet) (?:retain|contain|include|have) no \2 ([a-z]+)"
)
_ABSENT = re.compile(
    rf"{_OWNER}(?: i get back)? (?:lacks|has no|(?:doesn't|does not) "
    r"(?:include|contain|have|retain)) ([a-z]+) ([a-z]+)"
)
_VALIDATES = re.compile(
    r"^(?:(?:check|validate)s?|verify|verifies) | (?:is )?(?:checked|validated|verified)$"
)
_OMITS = re.compile(
    r"^(?:omit|exclude|drop|leave)s? |^before (?:dropping|omitting|excluding) |"
    r"(?:^| )(?:omitted|excluded|dropped|left) "
)
_JOIN = re.compile(r",? (?:but|and) | (?=before |without (?:saving|storing|keeping) )")


def _reported(text: str) -> tuple[str, str, str] | None:
    """Bind the parsed input or a missing output field to its owner."""
    if absent := _ABSENT.fullmatch(text):
        return absent[1], absent[2], absent[3]
    if parsed := _ACCEPTS.fullmatch(text):
        if bool(parsed[2]) != bool(parsed[4]) and parsed[3]:
            return parsed[1], parsed[3], ""
    if parse := re.fullmatch(rf"i (?:can )?parse {_OWNER} with {_SUFFIX}", text):
        if parse[2]:
            return parse[1], parse[2], ""
    if accepts := re.fullmatch(rf"(?:the )?parser accepts {_SUFFIX} on {_OWNER}", text):
        if accepts[1]:
            return accepts[2], accepts[1], ""
    return None


def _omission(text: str) -> tuple[str, str] | None:
    """A parser can drop an input, or construct the result without that input."""
    if builds := re.fullmatch(
        rf"{_OWNER} (?:is )?(?:built|assembled|constructed|created) without {_SUFFIX}", text
    ):
        return builds[1], builds[2] or ""
    if builds := re.fullmatch(
        rf"(?:build|assemble|construct|create)s? {_OWNER} without {_SUFFIX}", text
    ):
        return builds[1], builds[2] or ""
    if missing := re.fullmatch(rf"without (?:saving|storing|keeping) {_SUFFIX} in {_OWNER}", text):
        return missing[2], missing[1] or ""
    if not (verb := _OMITS.search(text)):
        return None
    # Passive ellipsis shares the subject of the preceding validation.
    subject = text[: verb.start()]
    target = text[verb.end() :]
    if " out of " in target:
        if not verb[0].strip().startswith("leave"):
            return None
        target = target.replace(" out of ", " from ")
    if subject:
        target = subject + " " + target
    elif target.startswith("from ") and verb[0].strip().endswith("ed"):
        target = "it " + target
    if result := re.fullmatch(rf"{_SUFFIX} from {_OWNER}", target):
        return result[2], result[1] or ""
    return None


def _request(query: str) -> _Request | None:
    if len(query) > 256 or not re.search(r"\bsuffix\b", query, re.I):
        return None
    owners: set[str] = set()
    values: set[str] = set()
    asked: dict[str, str] = {}
    description = ""
    for part in sentences(query):
        if not re.fullmatch(r"[A-Za-z ,']+", part.action) or re.search(
            r"[A-Za-z][A-Z]", part.action
        ):
            return None
        text = part.action.lower()
        if contrast := _CONTRAST.fullmatch(text):
            if description:
                return None
            owner, value, description = contrast.groups()
            owners.add(owner)
            values.add(value)
            continue
        if not _LOCATION.match(text):
            if part.asked:
                return None
            for report in re.split(",? (?:but|yet|whereas) ", text):
                if not (observed := _reported(report)):
                    return None
                owner, value, detail = observed
                if detail and description:
                    return None
                if not detail or owner not in _RESULT:
                    owners.add(owner)
                values.add(value)
                description = detail or description
            continue
        for clause in _JOIN.split(text):
            action = _LOCATION.sub("", clause.removeprefix("then ")).removeprefix("the parser ")
            if (verb := _VALIDATES.search(action)) and (
                checked := re.fullmatch(_SUFFIX, action[: verb.start()] + action[verb.end() :])
            ):
                role, value = "check", checked[1] or ""
            elif omitted := _omission(action):
                role = "omit"
                owner, value = omitted
                if owner not in _RESULT:
                    owners.add(owner)
            else:
                return None
            if role in asked or clause.startswith(("then ", "before ")) and "check" not in asked:
                return None
            asked[role] = clause
            if value:
                values.add(value)
    if len(asked) != 2 or len(owners) != 1 or len(values) != 1:
        return None
    return _Request(owners.pop(), values.pop(), description, tuple(asked.values()))


def can_omit(catalog: FileCatalog, query: str) -> bool:
    return bool(
        rust_package(catalog)
        and (req := _request(query))
        and len(catalog._owners.get(req.owner.title(), ())) == 1
        and _parser() is not None
    )


def omission_paths(
    query: str, sites: Mapping[bytes, str], digest: Callable[[str], bytes]
) -> tuple[str, ...]:
    req = _request(query)
    if not req or not (path := sites.get(digest(" ".join(req[:3])))):
        return ()
    # The guard and construction are separate, verified locations in one file.
    return (path,) if all(_locations(q, (path,)) for q in req.questions) else ()


def _owner(name: str, mod: _Module, root: _Module) -> Node | None:
    if name in mod.structs and name not in mod.imports:
        return mod.structs[name]
    if mod.imports.get(name) == "crate::" and name not in mod.types:
        return root.structs.get(name)
    return None


def _outputs(decl: Node, literal: Node, value: str, ty: str) -> bool:
    """Both the type declaration and the returned literal must agree on every field."""
    fields = _steps(decl.child_by_field_name("body"))
    assigned = _steps(literal.child_by_field_name("body"))
    names = set()
    for field in fields:
        if (
            field.type != "field_declaration"
            or not (name := _text(field.child_by_field_name("name")))
            or not name.isidentifier()
            or value in name.lower().split("_")
            or name.replace("_", "").lower() == ty.lower()
            or re.search(rf"\b{ty}\b", _text(field))
            or name in names
        ):
            return False
        names.add(name)
    return bool(
        names
        and len(assigned) == len(names)
        and all(n.type == "shorthand_field_initializer" for n in assigned)
        and {_text(n) for n in assigned} == names
    )


def _checked(branch: Node, rest: str) -> tuple[str, str] | None:
    """Only the remaining input escapes the block. No saving or forwarding the value."""
    if _code(branch.child_by_field_name("alternative")) != f"else{{{rest}}}":
        return None
    if not re.fullmatch(
        rf"(?:\w+\.is_some\(\)&&)?{rest}\.starts_with\('[!#%+,:;@~.-]'\)",
        _code(branch.child_by_field_name("condition")),
    ):
        return None
    body = _steps(branch.child_by_field_name("consequence"))
    if len(body) == 5 and re.fullmatch(r"\w+=\w+::\w+", _code(body[0])):
        body.pop(0)
    if len(body) != 4:
        return None
    trim, read, test, tail = body
    if (
        trim.type != "let_declaration"
        or _code(trim) != f"let{rest}=&{rest}[1..];"
        or read.type != "let_declaration"
        or test.type != "if_expression"
        or _text(tail) != rest
        or test.child_by_field_name("alternative")
    ):
        return None
    pair = re.fullmatch(rf"\((\w+),{rest}\)", _code(read.child_by_field_name("pattern")))
    call = re.fullmatch(rf"(\w+)\({rest}\)\?", _code(read.child_by_field_name("value")))
    if (
        not pair
        or not call
        or pair[1] == rest
        or _code(test.child_by_field_name("condition")) != pair[1] + ".is_empty()"
    ):
        return None
    failure = _steps(test.child_by_field_name("consequence"))
    if (
        len(failure) != 1
        or failure[0].type != "return_expression"
        or not re.fullmatch(r"returnErr\([\w:(),]+\)", _code(failure[0]))
        or re.search(rf"\b{pair[1]}\b", _text(failure[0]))
    ):
        return None
    return pair[1], call[1]


def _signature(fn: Node) -> tuple[str, str] | None:
    """One borrowed input and a typed result followed by the remaining input."""
    arg = re.fullmatch(r"\((\w+):&str\)", _code(fn.child_by_field_name("parameters")))
    result = re.fullmatch(
        r"Result<\(([A-Z][a-z]+)(?:,\w+)?,&str\),\w+>", _code(fn.child_by_field_name("return_type"))
    )
    if not arg or not result:
        return None
    return arg[1], result[1]


def _success(steps: list[Node], owner: str) -> tuple[Node, str] | None:
    """Locate the returned literal, directly or through the final binding."""
    if not steps or not (value := ok_value(steps.pop())) or value.type != "tuple_expression":
        return None
    items = _steps(value)
    if len(items) not in (2, 3) or any(n.type != "identifier" for n in items[1:]):
        return None
    literal = items[0]
    if literal.type == "identifier" and steps:
        bind = steps.pop()
        if (
            bind.type != "let_declaration"
            or _text(bind.child_by_field_name("pattern")) != _text(literal)
            or not (bound := bind.child_by_field_name("value"))
        ):
            return None
        literal = bound
    if literal.type != "struct_expression" or _text(literal.child_by_field_name("name")) != owner:
        return None
    return literal, _text(items[-1])


def _pair(step: Node, rest: str) -> str:
    """Only the data binding may be mutable. No aliases for the remainder."""
    if step.type != "let_declaration" or any(
        n.type == "mutable_specifier" for n in step.named_children
    ):
        return ""
    pattern = step.child_by_field_name("pattern")
    if not pattern or pattern.type != "tuple_pattern":
        return ""
    items = _steps(pattern)
    if len(items) != 2 or items[1].type != "identifier" or _text(items[1]) != rest:
        return ""
    first = items[0]
    if first.type == "mut_pattern":
        first = first.named_children[-1]
    return _text(first) if first.type == "identifier" and _text(first) != rest else ""


def _value_arm(body: list[Node], rest: str, *, false_flags: set[str] | None = None) -> list[Node]:
    """Take the branch that produces the optional value, past an empty case."""
    if len(body) != 1 or body[0].type != "if_expression":
        return body
    empty = body[0]
    if not re.fullmatch(
        rf"letSome\(\(_,{rest}\)\)=\w+\({rest}\)", _code(empty.child_by_field_name("condition"))
    ):
        return []
    skipped = _steps(empty.child_by_field_name("consequence"))
    if not skipped or _code(skipped[-1]) != f"(None,{rest})":
        return []
    for statement in skipped[:-1]:
        if not re.fullmatch(r"(?:\w+=(?:true|false)|if\w+\{\w+=\w+::\w+;\})", _code(statement)):
            return []
    other = _steps(empty.child_by_field_name("alternative"))
    if len(other) == 1 and other[0].type == "if_expression":
        guard = _code(other[0].child_by_field_name("condition"))
        if (
            not re.fullmatch(r"\w+", guard)
            or false_flags is not None
            and guard not in false_flags
            or not re.fullmatch(
                r"\{returnErr\([\w:(),]+\);\}", _code(other[0].child_by_field_name("consequence"))
            )
        ):
            return []
        other = _steps(other[0].child_by_field_name("alternative"))
    return _steps(other[0]) if len(other) == 1 and other[0].type == "block" else []


def _component(expr: Node, rest: str, delimiter: str) -> bool:
    """An earlier optional value must consume its own delimiter and return the new tail."""
    if expr.type != "if_expression":
        return False
    condition = _code(expr.child_by_field_name("condition"))
    guard = re.fullmatch(
        rf"(?:letSome\({rest}\)={rest}\.strip_prefix|(?:\w+\.is_some\(\)&&)?{rest}\.starts_with)\('([^'])'\)",
        condition,
    )
    default = _code(expr.child_by_field_name("alternative"))
    if not guard or guard[1] == delimiter:
        return False
    body = _steps(expr.child_by_field_name("consequence"))
    if body and re.fullmatch(r"\w+=\w+::\w+", _code(body[0])):
        body.pop(0)
    stripped = condition.startswith("letSome(")
    if stripped:
        if default != f"else{{(None,{rest})}}":
            return False
        body = _value_arm(body, rest)
    elif (
        not re.fullmatch(rf"else\{{\(\w+::\w+,{rest}\)\}}", default)
        or not body
        or _code(body.pop(0)) != f"let{rest}=&{rest}[1..];"
    ):
        return False
    if len(body) not in (2, 3) or not (name := _pair(body[0], rest)):
        return False
    if not re.fullmatch(rf"\w+\({rest}(?:,\w+)?\)\?", _code(body[0].child_by_field_name("value"))):
        return False
    if len(body) == 3 and not re.fullmatch(
        rf"if{name}\.is_empty\(\)\{{returnErr\([\w:(),]+\);\}}", _code(body[1])
    ):
        return False
    component = f"Some({name})" if stripped else name
    return _code(body[-1]) == f"({component},{rest})"


def parsed_components(
    steps: list[Node], source: str, rest: str, literal: Node, branch: Node | None = None
) -> bool:
    """Require each returned field to be a separate component of the parsed prefix."""
    if not steps or not rest.isidentifier() or not (field := _pair(steps[0], rest)):
        return False
    if not re.fullmatch(rf"\w+\({source}\)\??", _code(steps[0].child_by_field_name("value"))):
        return False
    condition = _code(branch.child_by_field_name("condition")) if branch else ""
    delimiter = condition[-3] if condition else ""
    seen = {field}
    for step in steps[1:]:
        expr = step.child_by_field_name("value")
        if step.type != "let_declaration" or not expr or _may_exit(step):
            return False
        if _code(step) == f"let{rest}={rest}.trim_start_matches('');":
            continue
        if not (name := _pair(step, rest)):
            # Position and wildcard flags may accompany the components.
            key = _text(step.child_by_field_name("pattern"))
            if (
                key in seen
                or key in (rest, source)
                or not key.isidentifier()
                or not re.fullmatch(
                    rf"(?:false|true|\w+::\w+|{source}\.len\(\)=={rest}\.len\(\))", _code(expr)
                )
            ):
                return False
            continue
        if name in seen or not (
            re.fullmatch(rf"\w+\({rest}(?:,\w+)?\)\?", _code(expr))
            or _component(expr, rest, delimiter)
        ):
            return False
        seen.add(name)
    if "&&" in condition and condition.partition(".")[0] not in seen:
        return False
    return {_text(n) for n in _steps(literal.child_by_field_name("body"))} <= seen


def _read_value(steps: list[Node], literal: Node, arg: str, rest: str) -> bool:
    """Require a direct read and optionally a single conversion of the read value."""
    if len(steps) not in (1, 2) or not (raw := _pair(steps[0], rest)):
        return False
    if not re.fullmatch(
        rf"\w+\({arg}(?:,\w+::\w+)?\)\?", _code(steps[0].child_by_field_name("value"))
    ):
        return False
    if len(steps) == 2:
        convert = steps[1]
        read = rf"\w+::\w+\({raw}\)"
        if convert.type != "let_declaration" or not re.fullmatch(
            rf"(?:{read}|unsafe\{{{read}\}})", _code(convert.child_by_field_name("value"))
        ):
            return False
        raw = _text(convert.child_by_field_name("pattern"))
        if raw == rest or not raw.isidentifier():
            return False
    fields = _steps(literal.child_by_field_name("body"))
    return (
        len(fields) == 1
        and fields[0].type == "shorthand_field_initializer"
        and _text(fields[0]) == raw
    )


def _value_type(value: str, callee: Node, mod: _Module, root: _Module) -> str:
    """The local reader must construct the named type and return the remaining input."""
    arg = re.fullmatch(r"\((\w+):&str\)", _code(callee.child_by_field_name("parameters")))
    pair = re.fullmatch(
        rf"Result<\(({value.title()}[A-Z][a-z]+),&str\),\w+>",
        _code(callee.child_by_field_name("return_type")),
    )
    if not arg or not pair or _owner(pair[1], mod, root) is None:
        return ""
    steps = _steps(callee.child_by_field_name("body"))
    out = _success(steps, pair[1])
    return pair[1] if out and _read_value(steps, out[0], arg[1], out[1]) else ""


def parsed_prefix(node: Node, source: str, owner: str) -> tuple[Node, str, str] | None:
    """Verify the returned struct and remainder through a final optional component."""
    steps = _steps(node.child_by_field_name("body"))
    if not (result := _success(steps, owner)):
        return None
    literal, rest = result
    if steps and _code(steps[-1]) == f"let{rest}={rest}.trim_start_matches('');":
        steps.pop()
    if not steps:
        return None
    read = steps.pop()
    if (
        read.type != "let_declaration"
        or _text(read.child_by_field_name("pattern")) != rest
        or not (branch := read.child_by_field_name("value"))
        or branch.type != "if_expression"
        or not (pair := _checked(branch, rest))
        or not parsed_components(steps, source, rest, literal, branch)
    ):
        return None
    return literal, *pair


def _site(node: Node, mod: _Module, root: _Module) -> tuple[str, str, str] | None:
    params = _signature(node)
    if not params:
        return None
    source, owner = params
    if not (decl := _owner(owner, mod, root)) or not (prefix := parsed_prefix(node, source, owner)):
        return None
    literal, value, helper = prefix
    if (
        helper in mod.imports
        or not (fn := mod.functions.get(helper))
        or fn.end_byte - fn.start_byte > 8192
        or len(re.findall(rf"\b{helper}\b", _text(node))) != 1
        or not (ty := _value_type(value, fn, mod, root))
        or not _outputs(decl, literal, value, ty)
    ):
        return None
    return owner.lower(), value, ty[len(value) :].lower()


def _sole_consumer(owner: str, load: ModuleLoader, sources: Mapping[str, str]) -> bool:
    """A second literal or type alias can hide a rival from the signature check."""
    found = constructed = False
    mentions = re.compile(rf"\b{owner}\b")
    for path, text in sources.items():
        if owner not in text:
            continue
        if not (match := re.fullmatch(r"src/(\w+)\.rs", path)) or not (module := load(match[1])):
            return False
        nodes = [module.root]
        while nodes:
            node = nodes.pop()
            nodes.extend(node.named_children)
            if node.type == "type_item" and mentions.search(
                _text(node.child_by_field_name("type"))
            ):
                # A trait implementation may name its output without parsing a suffix.
                if (
                    not node.parent
                    or node.parent.type != "declaration_list"
                    or "starts_with" in text
                    or "is_empty" in text
                ):
                    return False
            if node.type == "struct_expression" and mentions.search(
                _text(node.child_by_field_name("name"))
            ):
                if constructed:
                    return False
                constructed = True
            if node.type != "function_item":
                continue
            result = node.child_by_field_name("return_type")
            if (
                not result
                or result.type != "generic_type"
                or not _text(result.child_by_field_name("type")).endswith("Result")
            ):
                continue
            args = _steps(result.child_by_field_name("type_arguments"))
            if not args or args[0].type != "tuple_type":
                continue
            parts = _steps(args[0])
            if parts and mentions.search(_text(parts[0])):
                if found:
                    return False
                found = True
    return found and constructed


def omission_sites(
    catalog: FileCatalog,
    load: ModuleLoader | None,
    sources: Mapping[str, str],
    digest: Callable[[str], bytes],
) -> dict[bytes, str]:
    """Check each possible owner only in a unique physical module."""
    if not load:
        return {}
    found: dict[bytes, str] = {}
    remaining = 8
    for path, text in sources.items():
        if "starts_with" not in text or "is_empty" not in text or "?" not in text:
            continue
        if (
            not (match := re.fullmatch(r"src/(\w+)\.rs", path))
            or not (root := load("lib"))
            or (match[1] != "lib" and match[1] not in root.children)
            or not (mod := load(match[1]))
        ):
            return {}
        for key, node in mod.functions.items():
            if (
                "::" in key
                or node.end_byte - node.start_byte > 8192
                or "starts_with" not in _text(node)
            ):
                continue
            if info := _site(node, mod, root):
                owner = info[0].title()
                if not remaining:
                    return {}
                remaining -= 1
                if len(catalog._owners.get(owner, ())) != 1 or not _sole_consumer(
                    owner, load, sources
                ):
                    continue
                for desc in ("", info[2]):
                    code = digest(" ".join((*info[:2], desc)))
                    found[code] = "" if code in found else path
    return found

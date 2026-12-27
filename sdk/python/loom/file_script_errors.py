"""Connect a guarded TypeScript exception to the import supplying one of its values."""

from __future__ import annotations

import posixpath
import re
from collections.abc import Callable, Iterator, Mapping
from typing import TYPE_CHECKING, NamedTuple

from loom.file_behaviors import _parser
from loom.file_intent import _COMMAND, sentences
from loom.file_selection import _OTHER_INTENT, _OTHER_OWNER, _locations, _ordered_anchors

if TYPE_CHECKING:
    from tree_sitter import Node

    from loom.file_catalog import FileCatalog, _Declaration
    from loom.file_links import Link

_Terms = Callable[[str], Iterator[bytes]]
_Words = frozenset[bytes]
_ASK = re.compile(r"(?:where|how|what|which) ")
_OTHER = re.compile(
    r"\b(?:no|not|never|cannot|except|without|unless|excluding|instead|only|or|also|then|"
    r"neither|nor|else|other|references?|declarations?|definitions?|implements?|caller|callee)\b"
)
_ERROR = re.compile(r"\b(?:errors?|exceptions?)\b")
_NULLISH = re.compile(r"\b(?:undefined|null)\b")
_GENERATION = re.compile(
    r"\b(?:generate[sd]?|create[sd]?|makes?|made|builds?|built|produce[sd]?)\b"
)
_RANDOM = re.compile(r"\b(?:new|fresh|random)\b")
_REJECTION = re.compile(
    r"\b(?:triggers?|causes?|throw[sn]?|raise[sd]?|reject(?:s|ed)?|treat(?:s|ed)?|report(?:s|ed)?)\b"
)
_INSERTION = re.compile(r"\b(?:add(?:s|ed)?|includ(?:es?|ed)|insert(?:s|ed)?|put[st]?|show[sn]?)\b")
_MODE = re.compile(r"\b(?:build mode|environment|runtime mode)\b")
_DESCRIPTION = re.compile(r"\b(?:describ(?:es?|ed)|description|format(?:s|ted)?|representation)\b")


class ScriptError(NamedTuple):
    paths: tuple[str, str]
    rejects_null: bool
    caller: _Words
    message: _Words
    operation: _Words
    field: _Words


class _Request(NamedTuple):
    reverse: bool
    rejected: str
    report: _Words
    caller: _Words
    generated: _Words
    field: _Words = frozenset()


def _request(query: str, terms: _Terms) -> _Request | None:
    if len(query) > 256 or not _ERROR.search(query.lower()):
        return None
    parts = sentences(query)
    if (
        len(parts) not in (1, 2)
        or not re.fullmatch(r"[A-Za-z ,.?]+", query)
        or _OTHER.search(query.lower())
        or _OTHER_INTENT.search(query)
        or _OTHER_OWNER.search(query)
        or _ordered_anchors(query)
        or re.search(r"\b[A-Z]{2,}\b", query)
        or (
            len(parts) == 2
            and (parts[0].asked or _COMMAND.match(parts[0].action) or _ASK.match(parts[0].lower))
        )
    ):
        return None
    steps = parts[-1].action.lower().split(" and ")
    values = set(_NULLISH.findall(query.lower()))
    if len(steps) != 2 or not all(_ASK.match(s) for s in steps) or len(values) != 1:
        return None
    rejected = values.pop()
    report = frozenset(terms(parts[0].text)) if len(parts) == 2 else frozenset()
    for reverse in (False, True):
        error, helper = steps[::-1] if reverse else steps
        if not _ERROR.search(error) or _ERROR.search(helper):
            continue
        if _GENERATION.search(helper) and _RANDOM.search(helper):
            if not _REJECTION.search(error) or not _NULLISH.search(error):
                continue
            # Keep the field and operation requested of the generator separate
            # from the call whose result failed the check.
            target = _RANDOM.sub("", _GENERATION.sub("", helper))
            target = re.sub(r"\b(?:helper|method|file|value)\b", "", target)
            source = _REJECTION.sub("", _NULLISH.sub("", _ERROR.sub("", error)))
            source = re.sub(r"\b(?:result|response|return|value|returns)\b", "", source)
            caller, generated = frozenset(terms(source)), frozenset(terms(target))
            if caller and len(generated) >= 2:
                field, sep, _ = target.partition(" for ")
                return _Request(
                    reverse,
                    rejected,
                    report,
                    caller,
                    generated,
                    frozenset(terms(field)) if sep else frozenset(),
                )
        if (
            _INSERTION.search(error)
            and re.search(r"\btype\b", error)
            and _MODE.search(helper)
            and _DESCRIPTION.search(helper)
            and report
        ):
            detail = _DESCRIPTION.sub("", _MODE.sub("", helper))
            detail = re.sub(r"\b(?:change|affect|determine|choose|control)s?\b", "", detail)
            source = _INSERTION.sub("", _ERROR.sub("", error))
            source = re.sub(r"\b(?:type|message)\b", "", source)
            if not set(terms(detail)):
                return _Request(reverse, rejected, report, frozenset(terms(source)), frozenset())
    return None


def _links(catalog: FileCatalog) -> Iterator[Link]:
    for link in catalog._links:
        if link.kind == "calls" and all(
            d.kind == "function"
            and d.path.endswith(".ts")
            and d.start > 0
            and d.qualified.startswith(d.path[:-3].replace("/", ".") + "::")
            for d in (link.caller, link.target)
        ):
            yield link


def can_trace_error(catalog: FileCatalog, query: str, terms: _Terms) -> bool:
    if not catalog._links or not (request := _request(query, terms)):
        return False
    words = request.caller | request.generated | request.report
    return any(
        not words.isdisjoint(terms(link.caller.name + " " + link.target.name))
        and _locations(query, (link.caller.path, link.target.path))
        for link in _links(catalog)
    )


def script_error_paths(
    query: str, sites: tuple[ScriptError, ...], terms: _Terms
) -> tuple[str, ...]:
    if not sites or not (request := _request(query, terms)):
        return ()
    choices = set()
    for site in sites:
        if (
            site.rejects_null != (request.rejected == "null")
            or not request.field <= site.field
            or not request.caller <= site.caller
            or bool(site.field) != bool(request.generated)
            or not request.generated <= site.field | site.operation
            or (
                request.generated
                and (site.field.isdisjoint(request.generated) or not request.generated - site.field)
            )
        ):
            continue
        if request.report:
            support = request.report & (site.caller | site.message | site.operation)
            if (
                len(support) < 2
                or len(support) * 3 < len(request.report)
                or site.caller.isdisjoint(request.report)
            ):
                continue
            if not site.field and (
                len(support) < 3
                or len(support) * 2 < len(request.report)
                or not (site.message - site.caller) & request.report
            ):
                continue
        choices.add(site.paths[::-1] if request.reverse else site.paths)
    return _locations(query, choices.pop()) if len(choices) == 1 else ()


def _text(node: Node | None) -> str:
    return (node.text or b"").decode() if node else ""


def _field(node: Node, name: str) -> str:
    return _text(node.child_by_field_name(name))


def _children(node: Node | None) -> list[Node]:
    return [c for c in node.named_children if not c.is_extra] if node else []


def _one(node: Node | None) -> Node | None:
    items = _children(node)
    return items[0] if len(items) == 1 else None


def _statement(node: Node | None) -> Node | None:
    return _one(node) if node and node.type == "statement_block" else node


def _args(node: Node) -> list[Node]:
    return _children(node.child_by_field_name("arguments"))


def _imports(root: Node) -> Iterator[tuple[str, str, str]]:
    for statement in root.named_children:
        if statement.type != "import_statement" or any(
            c.type == "type" for c in statement.children
        ):
            continue
        source = _field(statement, "source")[1:-1]
        for clause in statement.named_children:
            if clause.type != "import_clause":
                continue
            for item in clause.named_children:
                if item.type == "identifier":
                    yield source, "default", _text(item)
                elif item.type == "namespace_import":
                    yield source, "*", _text(_one(item))
                elif item.type == "named_imports":
                    for name in _children(item):
                        if name.type == "import_specifier" and name.children[0].type != "type":
                            imported = _field(name, "name")
                            yield source, imported, _field(name, "alias") or imported


def _local_import(root: Node, path: str, target: str, exported: str) -> str:
    matches = []
    seen = set()
    for source, name, alias in _imports(root):
        if alias in seen:
            return ""
        seen.add(alias)
        if name != exported or not source.startswith(("./", "../")):
            continue
        resolved = posixpath.normpath(posixpath.join(posixpath.dirname(path), source))
        if resolved.removesuffix(".ts") == target[:-3]:
            matches.append(alias)
    return matches[0] if len(matches) == 1 else ""


_GLOBALS = {"Math", "process", "crypto", "undefined", "Error", "TypeError", "RangeError"}


def _functions(root: Node) -> dict[str, Node]:
    """Only module-level executable declarations can satisfy an import."""
    if any(alias in _GLOBALS for _, _, alias in _imports(root)):
        return {}
    functions: dict[str, Node] = {}
    changed = set()
    for statement in root.named_children:
        node = statement.child_by_field_name("declaration") or statement
        if node.type == "expression_statement" and (step := _one(node)):
            if step.type == "assignment_expression":
                changed.add(re.split(r"[.\[]", _field(step, "left"), maxsplit=1)[0])
        elif node.type == "function_declaration":
            name = _field(node, "name")
            if name in functions or name in _GLOBALS:
                return {}
            functions[name] = node
        elif node.type in {"lexical_declaration", "variable_declaration"}:
            for item in _children(node):
                name = _field(item, "name")
                if name in _GLOBALS:
                    return {}
                value = item.child_by_field_name("value")
                if not value or node.children[0].type != "const":
                    continue
                if value.type == "arrow_function":
                    functions[name] = value
                elif value.type == "object" and _plain_fields(value):
                    for pair in _children(value):
                        fn = pair.child_by_field_name("value")
                        if fn and fn.type == "arrow_function":
                            functions[name + "::" + _field(pair, "key")] = fn
    return {
        name: fn
        for name, fn in functions.items()
        if name.split("::")[0] not in changed and not any(c.type == "async" for c in fn.children)
    }


def _plain_fields(obj: Node) -> bool:
    pairs = _children(obj)
    names = {_field(c, "key") for c in pairs if c.type == "pair"}
    return len(names) == len(pairs) and all(name.isidentifier() for name in names)


def _export(root: Node, name: str) -> str:
    for statement in root.named_children:
        if statement.type != "export_statement":
            continue
        if _field(statement, "value") == name:
            return "default"
        decl = statement.child_by_field_name("declaration")
        if decl and decl.type == "lexical_declaration":
            decl = _one(decl)
        if decl and _field(decl, "name") == name:
            return "default" if any(c.type == "default" for c in statement.children) else name
    return ""


def _function(functions: dict[str, Node], row: _Declaration) -> Node | None:
    fn = functions.get(row.qualified.partition("::")[2])
    if fn and (fn.start_point.row + 1, fn.end_point.row + 1) == (row.start, row.end):
        return fn
    return None


def _guards(fn: Node, local: str) -> Iterator[Node]:
    """Consider direct checks and inline iteration, never a nested declaration."""
    pending = [fn]
    while pending:
        node = pending.pop()
        if node.type in (
            "required_parameter",
            "optional_parameter",
            "variable_declarator",
            "arrow_function",
            "function_declaration",
            "class_declaration",
        ):
            binding = (
                node.child_by_field_name("pattern")
                or node.child_by_field_name("parameter")
                or node.child_by_field_name("name")
            )
            if binding and (
                binding.type not in ("identifier", "type_identifier")
                or _text(binding) in {local, "undefined", "Error", "TypeError", "RangeError"}
            ):
                return
        if node.type == "assignment_expression" and _field(node, "left").split(".")[0] == local:
            return
        pending.extend(node.named_children)
    statements = _children(fn.child_by_field_name("body"))
    for step in statements:
        if step.type == "if_statement":
            yield step
        elif step.type == "expression_statement" and (call := _one(step)):
            if call.type == "call_expression" and _field(call, "function").endswith(".forEach"):
                args = _args(call)
                if args and args[0].type == "arrow_function":
                    statements.extend(_children(args[0].child_by_field_name("body")))


def _condition(guard: Node) -> tuple[str, Node] | None:
    check = _one(guard.child_by_field_name("condition"))
    if not check or check.type != "binary_expression":
        return None
    if _field(check, "operator") == "||":
        left = check.child_by_field_name("left")
        check = check.child_by_field_name("right")
        if (
            not left
            or not check
            or _field(left, "operator") != "!=="
            or _field(left, "left").split() != ["typeof", _field(check, "left")]
            or _field(left, "right") not in ("'object'", '"object"')
        ):
            return None
    if not check or check.type != "binary_expression" or _field(check, "operator") != "===":
        return None
    value = check.child_by_field_name("left")
    rejected = _field(check, "right")
    if value and value.type == "unary_expression" and _field(value, "operator") == "typeof":
        if rejected not in ("'undefined'", '"undefined"'):
            return None
        rejected = "undefined"
        value = value.child_by_field_name("argument")
    return (rejected, value) if value and rejected in ("null", "undefined") else None


def _message(guard: Node) -> tuple[str, list[Node]] | None:
    statement = _statement(guard.child_by_field_name("consequence"))
    if not statement or statement.type != "throw_statement":
        return None
    error = _one(statement)
    if (
        not error
        or error.type != "new_expression"
        or _field(error, "constructor") not in ("Error", "TypeError", "RangeError")
        or len(_args(error)) != 1
    ):
        return None
    text, values = [], []
    pending = _args(error)
    while pending:
        node = pending.pop()
        if node.type == "binary_expression" and _field(node, "operator") == "+":
            pending.extend(_children(node))
        elif node.type in ("template_string", "string"):
            for child in _children(node):
                if child.type == "string_fragment":
                    text.append(_text(child))
                elif child.type == "template_substitution" and (value := _one(child)):
                    values.append(value)
        elif node.type == "call_expression":
            values.append(node)
        else:
            return None
    return " ".join(text), values


def _returned(fn: Node) -> Node | None:
    body = fn.child_by_field_name("body")
    if body and body.type == "statement_block":
        ret = _one(body)
        return _one(ret) if ret and ret.type == "return_statement" else None
    return body


def _no_args(fn: Node) -> bool:
    return not fn.child_by_field_name("parameter") and not _children(
        fn.child_by_field_name("parameters")
    )


def _fresh(fn: Node, functions: dict[str, Node]) -> bool:
    """Trace one local producer through string conversions to a fresh primitive."""
    value = _returned(fn)
    if not value or not _no_args(fn):
        return False
    if value.type == "template_string":
        substitutions = [c for c in _children(value) if c.type == "template_substitution"]
        value = _one(substitutions[0]) if len(substitutions) == 1 else None
    if value and value.type == "call_expression" and not _args(value):
        if helper := functions.get(_field(value, "function")):
            value = _returned(helper) if _no_args(helper) else None
    for _ in range(8):
        if not value or value.type != "call_expression":
            return False
        callee = value.child_by_field_name("function")
        if _text(callee) in ("Math.random", "crypto.randomUUID") and not _args(value):
            return True
        if not callee or _field(callee, "property") not in (
            "toString",
            "substring",
            "slice",
            "split",
            "join",
            "replace",
        ):
            return False
        value = callee.child_by_field_name("object")
    return False


def _mode(check: Node | None) -> bool:
    return bool(
        check
        and check.type == "binary_expression"
        and _field(check, "operator") in ("===", "!==")
        and re.fullmatch(r"(?:process\.env\.\w+|import\.meta\.env\.MODE)", _field(check, "left"))
        and _field(check, "right")[1:-1] in ("development", "production", "test")
    )


def _alternate(fn: Node, arg: str) -> Node | None:
    """Follow the mode choice through either a conditional return or one reassignment."""
    choice = _returned(fn)
    if (
        choice
        and choice.type == "ternary_expression"
        and _mode(choice.child_by_field_name("condition"))
    ):
        for base, alt in (("consequence", "alternative"), ("alternative", "consequence")):
            if _field(choice, base).split() == ["typeof", arg]:
                return choice.child_by_field_name(alt)
    body = _children(fn.child_by_field_name("body"))
    if len(body) != 3:
        return None
    declaration, guard, ret = body
    initial = _one(declaration)
    if (
        declaration.type != "lexical_declaration"
        or declaration.children[0].type != "let"
        or not initial
        or initial.type != "variable_declarator"
        or not (key := _field(initial, "name"))
        or _field(initial, "value").split() != ["typeof", arg]
        or ret.type != "return_statement"
        or _text(_one(ret)) != key
        or guard.type != "if_statement"
        or guard.child_by_field_name("alternative")
        or not _mode(_one(guard.child_by_field_name("condition")))
    ):
        return None
    change = _one(_statement(guard.child_by_field_name("consequence")))
    if change and change.type == "assignment_expression" and _field(change, "left") == key:
        return change.child_by_field_name("right")
    return None


def _parameter(fn: Node) -> str:
    param = _one(fn.child_by_field_name("parameters"))
    return _field(param, "pattern") if param else _field(fn, "parameter")


def _describes(fn: Node, rejected: str) -> bool:
    """The detailed formatter must return a label for the rejected input."""
    param = _parameter(fn)
    if not param:
        return False
    for step in _children(fn.child_by_field_name("body")):
        if step.type == "if_statement":
            check = _condition(step)
            ret = _statement(step.child_by_field_name("consequence"))
            if (
                check
                and check[0] == rejected
                and _text(check[1]) == param
                and ret
                and ret.type == "return_statement"
            ):
                return _text(_one(ret)) in (f"'{rejected}'", f'"{rejected}"')
        if step.type == "return_statement":
            break
    choice = _returned(fn)
    return bool(
        choice
        and choice.type == "ternary_expression"
        and _field(choice, "condition").split() == [param, "===", rejected]
        and _field(choice, "consequence") in (f"'{rejected}'", f'"{rejected}"')
    )


def _formatter(fn: Node, functions: dict[str, Node], rejected: str) -> bool:
    arg = _parameter(fn)
    call = _alternate(fn, arg)
    return bool(
        arg
        and call
        and call.type == "call_expression"
        and [_text(value) for value in _args(call)] == [arg]
        and (detail := functions.get(_field(call, "function")))
        and _describes(detail, rejected)
    )


def _field_call(value: Node, callee: str) -> Iterator[str]:
    if value.type != "call_expression":
        return
    for obj in _args(value):
        if obj.type != "object" or not _plain_fields(obj):
            continue
        for pair in _children(obj):
            call = pair.child_by_field_name("value")
            if (
                call
                and call.type == "call_expression"
                and _field(call, "function") == callee
                and not _args(call)
            ):
                yield _field(pair, "key")


def _sites(
    link: Link,
    caller: Node,
    root: Node,
    target: Node,
    functions: dict[str, Node],
    module: Node,
    terms: _Terms,
) -> Iterator[ScriptError]:
    a, b = link.caller, link.target
    owner, *member = b.qualified.split("::")[1:]
    exported = _export(module, owner)
    if not exported or not (local := _local_import(root, a.path, b.path, exported)):
        return
    callee = ".".join([local, *member])
    # Classify the target once, even when the caller has many guards.
    fresh = _fresh(target, functions)
    labels = {value for value in ("null", "undefined") if _formatter(target, functions, value)}
    if not fresh and not labels:
        return
    operation = frozenset(terms(b.name))
    for guard in _guards(caller, local):
        if not (check := _condition(guard)) or not (message := _message(guard)):
            continue
        rejected, value = check
        text, inserts = message
        paths = a.path, b.path
        message_words = frozenset(terms(text))
        if (
            value.type == "identifier"
            and any(
                node.type == "call_expression"
                and _field(node, "function") == callee
                and [_text(v) for v in _args(node)] == [_text(value)]
                for node in inserts
            )
            and rejected in labels
        ):
            names = frozenset(terms(a.name + " " + _text(value)))
            yield ScriptError(
                paths, rejected == "null", names, message_words, frozenset(), frozenset()
            )
        if fresh:
            names = frozenset(terms(a.name + " " + _field(value, "function")))
            for field in _field_call(value, callee):
                # An empty field marks a formatter. A generator needs a searchable key.
                if not (key := frozenset(terms(field))):
                    continue
                yield ScriptError(
                    paths,
                    rejected == "null",
                    names,
                    message_words,
                    operation,
                    key,
                )


def script_errors(
    catalog: FileCatalog, sources: Mapping[str, str], terms: _Terms
) -> tuple[ScriptError, ...]:
    """Cap repeated work across links. Retain only path pairs, guard kind and term digests."""
    links = list(_links(catalog))
    if not links:
        return ()
    paths = [d.path for link in links for d in (link.caller, link.target)]
    if sum(len(sources[p]) for p in paths) > 1024 * 1024 or not (parser := _parser(".ts")):
        return ()
    parsed = {}
    for path in sorted(set(paths)):
        root = parser.parse(sources[path].encode()).root_node
        if not root.has_error:
            parsed[path] = root, _functions(root)
    result: list[ScriptError] = []
    for link in links:
        if link.caller.path not in parsed or link.target.path not in parsed:
            continue
        root, callers = parsed[link.caller.path]
        module, functions = parsed[link.target.path]
        caller = _function(callers, link.caller)
        target = _function(functions, link.target)
        if caller and target:
            result.extend(_sites(link, caller, root, target, functions, module, terms))
    return tuple(result)

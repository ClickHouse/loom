"""Follow a Java fallback to a bounded read of the same input."""

from __future__ import annotations

import re
from collections import Counter
from collections.abc import Callable, Iterator, Mapping
from typing import TYPE_CHECKING, NamedTuple

from loom.file_endpoints import (
    _BUDGET,
    _MAX_FILE,
    _imports,
    _matches_span,
    _parser,
    _statements,
    _text,
    _type,
    _walk,
)
from loom.file_intent import sentences
from loom.file_selection import _OTHER_INTENT, _locations, _parts, _root, _spelling

if TYPE_CHECKING:
    from tree_sitter import Node, Parser

    from loom.file_catalog import FileCatalog, _Declaration

_RETRY = re.compile(
    r"[Ww]here does (?:the )?([a-z]+) (?:fall back to|switch to|use|try) "
    r"([A-Z]\w*(?:[ -]\d+)?) (?:when|if|after) (?:the )?(?:configured )?([a-z]+) fails?"
)
_DROP = re.compile(
    r"(?:(?:are|is) (?:the )?(?:extra|excess|surplus|remaining) ([a-z]+) "
    r"(?:discarded|dropped|skipped|ignored)|"
    r"does it (?:drop|discard|skip|ignore) (?:the )?(?:extra|excess|surplus|remaining) ([a-z]+))"
)
_AMOUNT = "zero one two three four five six seven eight nine ten eleven twelve".split()
_WIDTH = re.compile(
    r"(?:[Aa]n?|[Tt]he) [a-z]+ (?:containing|with) (\w+) (?:([a-z]+) )?([a-z]+) "
    r"(?:is (?:cut short|truncated|clipped)|loses (?:data|precision))"
    r"(?: when (?:I|we) ([a-z]+) it as (?:an? )?([A-Z]\w+))?"
)


class _Request(NamedTuple):
    target: str
    role: str
    attempts: str
    unit: str
    amount: int = 0
    field: str = ""
    result: str = ""


def _request(catalog: FileCatalog, query: str) -> _Request | None:
    parts = sentences(query)
    if len(parts) not in (1, 2) or _OTHER_INTENT.search(query):
        return None
    left, _, right = parts[-1].action.partition(" and where ")
    start, end = _RETRY.fullmatch(left.removesuffix(",")), _DROP.fullmatch(right)
    if not start or not end:
        return None
    role, name, attempts = start.groups()
    # Keep a protocol number with its name, including when prose separates them.
    prefix = re.sub("[ -]", "", name)
    if len(prefix) < 3:
        return None
    targets = [
        n
        for n, rows in catalog._owners.items()
        if n.startswith(prefix)
        and (n == prefix or n[len(prefix)].isupper())
        and any(r.kind == "class" and r.path.endswith(".java") for r in rows)
    ]
    if len(targets) != 1 or not _type(catalog, targets[0]):
        return None
    request = _Request(targets[0], _root(role), _root(attempts), _root(end[1] or end[2]))
    if len(parts) == 1:
        return request
    if parts[0].asked or not (report := _WIDTH.fullmatch(parts[0].text)):
        return None
    number, field, unit, verb, result = report.groups()
    if _root(unit) != request.unit or (verb and _root(verb) != _root(role.removesuffix("er"))):
        return None
    count = _AMOUNT.index(number) if number in _AMOUNT else int(number) if number.isdigit() else 0
    if not count:
        return None
    return request._replace(
        amount=count, field=_root((field or "").removesuffix("al")), result=result or ""
    )


def can_retry(catalog: FileCatalog, query: str, paths: tuple[str, ...]) -> bool:
    return bool(
        len(paths) >= 2
        and " and where " in query
        and _request(catalog, query)
        and _locations(query, paths[:2])
        and _parser() is not None
    )


class Fallback(NamedTuple):
    paths: tuple[str, str]
    owner: str
    actor: frozenset[bytes]
    attempts: frozenset[bytes]
    result: bytes
    unit: bytes
    field: bytes
    width: int


def fallback_paths(
    catalog: FileCatalog,
    query: str,
    sites: tuple[Fallback, ...],
    digest: Callable[[str], bytes],
) -> tuple[str, ...]:
    if not sites or not (ask := _request(catalog, query)):
        return ()
    pairs = [
        site.paths
        for site in sites
        if site.owner == ask.target
        and digest(ask.role) in site.actor
        and digest(ask.attempts) in site.attempts
        and digest(ask.unit) == site.unit
        and (not ask.field or digest(ask.field) == site.field)
        and (not ask.result or digest(ask.result) == site.result)
        and (not ask.amount or ask.amount > site.width)
    ]
    return _locations(query, pairs[0]) if len(pairs) == 1 else ()


class _Class(NamedTuple):
    node: Node
    imports: dict[str, str]
    methods: dict[str, Node]


def _name(node: Node) -> str:
    return _text(node.child_by_field_name("name"))


def _body(node: Node) -> list[Node]:
    return _statements(node.child_by_field_name("body"))


def _class(catalog: FileCatalog, root: Node, row: _Declaration) -> _Class | None:
    """Keep only unambiguous top-level methods with the exact indexed spans."""
    imports = {"String": "java.lang.String"}
    types = []
    for item in _statements(root):
        if item.type == "import_declaration":
            match = re.fullmatch(r"import ([\w.]+\.(\w+));", _text(item))
            if not match or match[2] in imports or match[2] == "Math":
                return None
            imports[match[2]] = match[1]
        elif item.type != "package_declaration":
            types.append(item)
    if root.has_error or len(types) != 1:
        return None
    cls = types[0]
    if (
        cls.type != "class_declaration"
        or _name(cls) != row.name
        or "public" not in {n.type for n in cls.children[0].children}
        or not _matches_span(cls, row)
        or cls.child_by_field_name("interfaces")
    ):
        return None
    # Fields, parameters and nested types may shadow a static receiver.
    names = {"Math", "String", row.name}
    for node in _walk(cls):
        if node == cls or node.type in {"constructor_declaration", "method_invocation"}:
            continue
        if _name(node) in names or (
            node.type == "type_parameter" and _text(node).split()[0] in names
        ):
            return None
    members = [n for n in _body(cls) if n.type == "method_declaration"]
    counts = Counter(map(_name, members))
    methods = {}
    for method in members:
        name = _name(method)
        if counts[name] != 1:
            continue
        rows = [
            d for d in catalog._owners.get(name, ()) if d.qualified == row.qualified + "." + name
        ]
        if (
            len(rows) == 1
            and rows[0].kind == "function"
            and rows[0].tier == "treesitter"
            and rows[0].path == row.path
            and _matches_span(method, rows[0])
        ):
            methods[name] = method
    return _Class(cls, imports, methods)


def _returned_call(statement: Node, receiver: str, value: str) -> str:
    """Whitespace and comments do not distinguish calls on the same identifier."""
    expressions = _statements(statement)
    if statement.type != "return_statement" or len(expressions) != 1:
        return ""
    call = expressions[0]
    args = _statements(call.child_by_field_name("arguments"))
    if (
        call.type != "method_invocation"
        or call.child_by_field_name("type_arguments")
        or _text(call.child_by_field_name("object")) != receiver
        or len(args) != 1
        or _text(args[0]) != value
    ):
        return ""
    return _name(call)


def _retry(loop: Node, value: str) -> str:
    """A successful attempt returns. Only a caught failure goes on to the next attempt."""
    if loop.type == "synchronized_statement":
        body = _body(loop)
        if len(body) != 1:
            return ""
        loop = body[0]
    if loop.type != "enhanced_for_statement":
        return ""
    receiver = _name(loop)
    items = _text(loop.child_by_field_name("value"))
    steps = _body(loop)
    if not items.isidentifier() or not steps or steps[-1].type != "try_statement":
        return ""
    call, *handlers = _statements(steps[-1])
    if not handlers or handlers[0].type != "catch_clause":
        return ""
    if len(steps) == 2 and len(handlers) == 2 and handlers[1].type == "finally_clause":
        saved = re.fullmatch(rf"\w+ (\w+) = {receiver}\.\w+\(\);", _text(steps[0]))
        if not saved or not re.fullmatch(
            rf"finally\s*\{{\s*{receiver}\.\w+\({saved[1]}\);\s*\}}", _text(handlers[1])
        ):
            return ""
    elif len(steps) != 1 or len(handlers) != 1:
        return ""
    actions = _statements(call)
    if _body(handlers[0]) or len(actions) != 1 or not _returned_call(actions[0], receiver, value):
        return ""
    return items


def _attempt(method: Node, target: str) -> tuple[str, str, str] | None:
    parameters = _text(method.child_by_field_name("parameters"))
    actor = re.fullmatch(r"\((\w+) (\w+)\)", parameters)
    steps = _body(method)
    if not actor or len(steps) != 3:
        return None
    read, loop, last = steps
    value = re.fullmatch(rf"String (\w+) = {actor[2]}\.\w+\(\);", _text(read))
    if not value or not (attempts := _retry(loop, value[1])):
        return None
    if last.type == "try_statement":
        handlers = _statements(last)
        if len(handlers) != 2 or handlers[1].type != "catch_clause":
            return None
        statements = _statements(handlers[0])
        failure = _body(handlers[1])
        if len(statements) != 1 or len(failure) != 1 or failure[0].type != "throw_statement":
            return None
        last = statements[0]
    if call := _returned_call(last, target, value[1]):
        return actor[1], attempts, call
    return None


def _static(method: Node, result: str, state: str = "") -> re.Match[str] | None:
    modifiers = {c.type for c in method.children[0].children}
    if (
        "static" not in modifiers
        or ("public" not in modifiers and not state)
        or _text(method.child_by_field_name("type")) != result
        or method.child_by_field_name("type_parameters")
    ):
        return None
    suffix = rf", {state} \w+" if state else ""
    return re.fullmatch(
        rf"\(String (\w+){suffix}\)", _text(method.child_by_field_name("parameters"))
    )


# Match three adjacent statements, omitting only comments between them.
_RANGE = re.compile(
    r"int (?P<stop>\w+) = (?P<scan>\w+)\((?P<value>\w+), (?P<cursor>\w+)(?: \+ 1)?\); "
    r"int (?P<bound>\w+) = Math\.min\((?P=stop), (?P=cursor) \+ (?P<width>[1-9]\d{0,7})\); "
    r"\w+ (?P<field>\w+) = (?P<take>\w+)\((?P=value), (?P=cursor), (?P=bound)\);"
)


def _component(switch: Node, read: re.Match[str]) -> str:
    """A length switch can scale one clipped field into a single local."""
    if _text(switch.child_by_field_name("condition")) != f"({read['bound']} - {read['cursor']})":
        return ""
    field = read["field"]
    groups = _body(switch)
    output = ""
    used = False
    for i, group in enumerate(groups):
        parts = _statements(group)
        if len(parts) == 3 and _text(parts[2]) == "break;":
            parts.pop()
        elif i != len(groups) - 1:
            return ""
        if len(parts) != 2 or not re.fullmatch(r"case [0-9]+|default", _text(parts[0])):
            return ""
        assign = re.fullmatch(
            rf"(\w+) = (0|{field}(?: \* [1-9][0-9]*|\.length\(\))?);", _text(parts[1])
        )
        if not assign or (output and output != assign[1]) or assign[1] in read.groups():
            return ""
        output = assign[1]
        used |= assign[2] != "0"
    return output if used else ""


def _marker(guard: Node, before: list[Node], read: re.Match[str]) -> bool:
    """Only a positive availability or delimiter check may enclose a component."""
    value, cursor = read["value"], read["cursor"]
    condition = _text(guard.child_by_field_name("condition"))[1:-1]
    check = rf"\w+\({value}, {cursor}, '.'\)"
    if condition == f"{value}.length() > {cursor}" or re.fullmatch(check, condition):
        return True
    if condition.isidentifier():
        return any(re.fullmatch(rf"boolean {condition} = {check};", _text(n)) for n in before)
    char = re.fullmatch(r"(\w+) != '.'(?: && \1 != '.')*", condition)
    return bool(
        char and before and _text(before[-1]) == f"char {char[1]} = {value}.charAt({cursor});"
    )


def _after_guards(method: Node, block: Node, read: re.Match[str]) -> list[Node]:
    """Walk out only through consecutive positive branches into the main result path."""
    while (guard := block.parent) and guard.type == "if_statement":
        outer = guard.parent
        if not outer or outer.type != "block" or guard.child_by_field_name("alternative"):
            return []
        steps = _statements(outer)
        i = steps.index(guard)
        if not _marker(guard, steps[:i], read):
            return []
        block = outer
        if i + 1 == len(steps):
            continue
        parent = outer.parent
        if outer == method.child_by_field_name("body") or (
            parent and parent.type == "try_statement" and parent in _body(method)
        ):
            return steps[i + 1 :]
        break
    return []


def _written(node: Node) -> str:
    if node.type == "assignment_expression":
        return _text(node.child_by_field_name("left")).strip("() ")
    if node.type == "update_expression":
        return _text(_statements(node)[0]).strip("() ")
    return ""


def _consumes(node: Node, read: re.Match[str]) -> bool:
    """Only a bounded read or a checked delimiter may advance an earlier field."""
    value, cursor = read["value"], read["cursor"]
    parent = node.parent
    if not parent:
        return False
    if parent.type == "argument_list":
        call = parent.parent
        return bool(
            call
            and call.type == "method_invocation"
            and _name(call) == read["take"]
            and not call.child_by_field_name("object")
            and re.fullmatch(
                rf"\({value}, {cursor}(?: \+= 1)?, {cursor} \+= [1-9][0-9]*\)", _text(parent)
            )
        )
    block = parent.parent
    guard = block.parent if block else None
    return bool(
        guard
        and guard.type == "if_statement"
        and guard.child_by_field_name("consequence") == block
        and _statements(block)[0] == parent
        and _text(node) == f"{cursor} += 1"
        and re.fullmatch(
            rf"\(\w+\({value}, {cursor}, '.'\)\)", _text(guard.child_by_field_name("condition"))
        )
    )


def _position(method: Node, read: re.Match[str], first: Node) -> str | None:
    """Check the cursor's origin and return its optional write back to the same state."""
    params = _statements(method.child_by_field_name("parameters"))
    state = _name(params[1]) if len(params) == 2 else ""
    cursor = read["cursor"]
    setter = None
    for node in _walk(method):
        written = _written(node)
        if state and written == state:
            return None
        if node.start_byte >= first.start_byte:
            continue
        if written == cursor and not _consumes(node, read):
            return None
        if node.type != "variable_declarator" or _name(node) != cursor:
            continue
        decl = node.parent
        if (
            setter is not None
            or not decl
            or not decl.parent
            or decl.parent.end_byte < first.end_byte
        ):
            return None
        if _text(decl) == f"int {cursor} = 0;":
            setter = ""
        elif state and (
            getter := re.fullmatch(rf"int {cursor} = {state}\.(\w+)\(\);", _text(decl))
        ):
            suffix = getter[1].removeprefix("get")
            setter = f"{state}.set{suffix}({cursor});" if suffix != getter[1] else ""
        else:
            return None
    return setter


def _assembled(method: Node, block: Node, read: re.Match[str], output: str, position: str) -> bool:
    """The final setter must use that component on the receiver whose result is returned."""
    tail = _after_guards(method, block, read)
    if len(tail) < 2 or not (end := re.fullmatch(r"return (\w+)\.get\w+\(\);", _text(tail[-1]))):
        return False
    obj = end[1]
    value, cursor = read["value"], read["cursor"]
    # An earlier return is compatible only at the end of the input.
    for n in _walk(method):
        if n.type != "return_statement" or n == tail[-1]:
            continue
        guard = n.parent.parent if n.parent else None
        if (
            n.start_byte > block.start_byte
            or _text(n) != _text(tail[-1])
            or not guard
            or guard.type != "if_statement"
            or not re.fullmatch(
                rf"\((?:!\w+ && \()?{value}\.length\(\) <= {cursor}\)?\)",
                _text(guard.child_by_field_name("condition")),
            )
        ):
            return False
    setter = tail[-2]
    if len(tail) > 2 and position and _text(setter) == position:
        if position.startswith(obj + "."):
            return False
        setter = tail[-3]
    if not re.fullmatch(rf"{obj}\.set\w*\((?:[\w.]+, )?{output}\);", _text(setter)):
        return False
    if not any(re.fullmatch(rf"\w+ {obj} = new \w+\([^;]*\);", _text(n)) for n in tail):
        return False
    for step in tail:
        for n in _walk(step):
            if _written(n) == cursor and not re.fullmatch(
                rf"{cursor} \+= (?:[0-9]+|\w+\.length\(\))", _text(n)
            ):
                return False
            if n.type != "identifier":
                continue
            name = _text(n)
            if name == output and step != setter:
                return False
            if name == value and _text(n.parent) not in (
                f"{value}.length()",
                f"{value}.charAt({cursor})",
                f"{value}.substring({cursor})",
            ):
                return False
    return True


def _advanced(
    method: Node, block: Node, read: re.Match[str], steps: list[Node], start: int
) -> bool:
    if block == method.child_by_field_name("body") and start != 1:
        return False
    position = _position(method, read, steps[start])
    if position is None:
        return False
    steps = steps[start + 3 :]
    output = read["field"]
    if steps[0].type == "local_variable_declaration" and re.fullmatch(r"\w+ \w+;", _text(steps[0])):
        steps = steps[1:]
    if steps and steps[0].type == "switch_expression":
        if not (output := _component(steps[0], read)):
            return False
        steps = steps[1:]
    if not steps or _text(steps[0]) != f"{read['cursor']} = {read['stop']};":
        return False
    if block != method.child_by_field_name("body"):
        return len(steps) == 1 and _assembled(method, block, read, output, position)
    result = _text(method.child_by_field_name("type"))
    return len(steps) == 2 and _text(steps[1]) in (
        f"return {output};",
        f"return new {result}({output});",
    )


def _ranges(method: Node, value: str) -> Iterator[tuple[str, str, int]]:
    if any(
        n.type in ("class_body", "lambda_expression", "while_statement", "for_statement")
        or (
            n.type == "if_statement"
            and re.search(r"\b(?:false|true)\b", _text(n.child_by_field_name("condition")))
        )
        or (n.type == "assignment_expression" and _text(n.child_by_field_name("left")) == value)
        for n in _walk(method)
    ):
        return
    for block in _walk(method):
        if block.type != "block":
            continue
        steps = _statements(block)
        for i in range(len(steps) - 3):
            triple = steps[i : i + 3]
            if any(n.type != "local_variable_declaration" for n in triple):
                continue
            read = _RANGE.fullmatch(" ".join(map(_text, triple)))
            if (
                read
                and read["value"] == value
                and (words := _spelling(read["scan"]))
                and {"end", "non"}.intersection(words[:-1])
                and _advanced(method, block, read, steps, i)
            ):
                yield words[-1], _root(read["field"]), int(read["width"])


def _consumed(
    cls: _Class, owner: _Declaration, name: str, result: str
) -> Iterator[tuple[str, str, int]]:
    entry = cls.methods.get(name)
    if not entry or not (arg := _static(entry, result)):
        return
    steps = _body(entry)
    if len(steps) >= 3 and (state := re.fullmatch(r"(\w+) (\w+) = new \1\(0\);", _text(steps[0]))):
        call = re.fullmatch(
            rf"{result} (\w+) = {owner.name}\.(\w+)\({arg[1]}, {state[2]}\);", _text(steps[1])
        )
        if not call or _text(steps[-1]) != f"return {call[1]};":
            return
        # A wrapper may check how far the delegate read before returning its result.
        if checks := steps[2:-1]:
            index = re.fullmatch(rf"int (\w+) = {state[2]}\.\w+\(\);", _text(checks[0]))
            if len(checks) != 2 or not index or checks[1].type != "if_statement":
                return
            guard = checks[1]
            failure = _statements(guard.child_by_field_name("consequence"))
            if (
                _text(guard.child_by_field_name("condition"))
                != f"({index[1]} != {arg[1]}.length())"
                or guard.child_by_field_name("alternative")
                or len(failure) != 1
                or failure[0].type != "throw_statement"
            ):
                return
        entry = cls.methods.get(call[2])
        if not entry or not (arg := _static(entry, result, state[1])):
            return
    yield from _ranges(entry, arg[1])


def _sites(
    catalog: FileCatalog,
    sources: Mapping[str, str],
    parser: Parser,
    root: Node,
    caller: _Declaration,
    target: _Declaration,
    digest: Callable[[str], bytes],
) -> Iterator[Fallback]:
    cls = _class(catalog, root, caller)
    if not cls or target.name not in (imports := _imports(root, caller, catalog, sources)):
        return
    if (
        sum(
            n.type in {"identifier", "type_identifier"} and _text(n) == target.name
            for n in _walk(cls.node)
        )
        != 1
    ):
        return
    if parent := cls.node.child_by_field_name("superclass"):
        base = re.fullmatch(r"extends (\w+)(?:<\w+>)?", _text(parent))
        if not base or base[1] not in imports or not (row := _type(catalog, base[1])):
            return
        inherited = sources[row.path]
        if len(inherited.encode()) > _MAX_FILE or target.name in inherited or "\\u" in inherited:
            return
        direct = _class(catalog, parser.parse(inherited.encode()).root_node, row)
        if not direct or direct.node.child_by_field_name("superclass"):
            return
    other = parser.parse(sources[target.path].encode()).root_node
    helper = _class(catalog, other, target)
    if not helper or helper.node.child_by_field_name("superclass"):
        return
    for method in cls.methods.values():
        result = _text(method.child_by_field_name("type"))
        if (
            result not in cls.imports
            or cls.imports[result] != helper.imports.get(result)
            or not (via := _attempt(method, target.name))
        ):
            continue
        actor, attempts, operation = via
        for unit, field, width in _consumed(helper, target, operation, result):
            yield Fallback(
                (caller.path, target.path),
                target.name,
                frozenset(map(digest, _parts(actor))),
                frozenset(map(digest, _parts(attempts))),
                digest(result),
                digest(unit),
                digest(field),
                width,
            )


def java_fallbacks(
    catalog: FileCatalog, sources: Mapping[str, str], digest: Callable[[str], bytes]
) -> tuple[Fallback, ...]:
    candidates = {
        row.name: row
        for path, text in sources.items()
        if "Math.min(" in text
        and (row := _type(catalog, path.rsplit("/", 1)[-1][:-5]))
        and row.path == path
    }
    if not candidates or "Math" in catalog._owners or "String" in catalog._owners:
        return ()
    routes = [
        (path, candidates[name])
        for path, text in sources.items()
        for name in sorted(candidates.keys() & re.findall(r"\w+", text))
        if candidates[name].path != path
    ]
    if not routes or len(routes) > 8:
        return ()
    files = [sources[p] for path, target in routes for p in (path, target.path)]
    # Reserve a file for each possible superclass before parsing the first caller.
    inherited = sum(_MAX_FILE for path, _ in routes if "extends" in sources[path])
    if (
        any(len(text.encode()) > _MAX_FILE or "\\u" in text for text in files)
        or inherited + sum(len(text.encode()) for text in files) > _BUDGET
        or not (parser := _parser())
    ):
        return ()
    # Count possible callers before rejecting unsupported syntax, overloads or stale spans.
    roots = {p: parser.parse(sources[p].encode()).root_node for p, _ in routes}
    callers = [
        (path, target)
        for path, target in routes
        if roots[path].has_error
        or any(
            n.type in {"identifier", "type_identifier"} and _text(n) == target.name
            for n in _walk(roots[path])
        )
    ]
    counts = Counter(target.name for _, target in callers)
    return tuple(
        site
        for path, target in callers
        if counts[target.name] == 1
        and (owner := _type(catalog, path.rsplit("/", 1)[-1][:-5]))
        and owner.path == path
        for site in _sites(catalog, sources, parser, roots[path], owner, target, digest)
    )

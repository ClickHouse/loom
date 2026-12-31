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
from loom.file_intent import LocationPair, paired_locations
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
_READ = re.compile(
    r"([A-Z]\w*|[Tt]he reader) (?:reads?|parses?) (?:an? |the )?([A-Z]\w*(?:[ -]\d+)?) "
    r"(?:timestamp|time|date|value|number|string|input) "
    r"(?:ending (?:in|with)|with the suffix) ([`'\"]?)\.(\d+)([A-Z]?)\3 "
    r"(?:into|as) (?:an? )?((?:[a-z]\w*\.)*[A-Z]\w*),? "
    r"(?:even (?:though|when|if)|although|when|after) (?:my |the |our )?"
    r"(?:configured |custom )?([a-z]+(?: [a-z]+)?) "
    r"(?:fails?(?: to match)?|(?:does|do)(?:n't| not) match)"
)
_SWITCH = re.compile(
    r"(?:(?:where|how) does (?:it|the reader) |(?:which|what) (?:file|method|class) )"
    r"(?:(?:switch(?:es)?|changes?) parsers|falls? back to (?:another|a different) parser)"
)
_VALUE = re.compile(
    r"(?:(?:what (?:makes|causes)|(?:where|how) does) (?:the (?:result|value)|it) "
    r"(?:to )?(?:land at|end up (?:at|with)|become)|"
    r"(?:where|how) is (?:the (?:result|value|fraction)|it) (?:truncated|clipped) to|"
    r"(?:what|which (?:method|helper|file)) (?:produces|yields|returns)) "
    r"(\d+) ?([a-z]+)"
)
_UNITS = {"ms": "millisecond", "us": "microsecond", "ns": "nanosecond"}


class _Observation(NamedTuple):
    subject: str
    widths: frozenset[int]
    marker: str
    output: str


class _Request(NamedTuple):
    target: str
    role: str
    attempts: str
    unit: str
    amount: int = 0
    field: str = ""
    result: str = ""
    observation: _Observation | None = None


def _target(catalog: FileCatalog, name: str) -> str:
    # Keep a protocol number with its name, including when prose separates them.
    prefix = re.sub("[ -]", "", name)
    if len(prefix) < 3:
        return ""
    targets = [
        n
        for n, rows in catalog._owners.items()
        if n.startswith(prefix)
        and (
            n == prefix
            or n[len(prefix)].isupper()
            or (prefix.isalpha() and n[len(prefix)].isdigit())
        )
        and any(r.kind == "class" and r.path.endswith(".java") for r in rows)
    ]
    return targets[0] if len(targets) == 1 and _type(catalog, targets[0]) else ""


def _observed(catalog: FileCatalog, pair: LocationPair) -> _Request | None:
    if not _SWITCH.fullmatch(pair.first.lower()) or not (value := _VALUE.fullmatch(pair.second)):
        return None
    report = _READ.fullmatch(pair.report)
    if not report or not (target := _target(catalog, report[2])):
        return None
    subject, _, _, digits, marker, result, setting = report.groups()
    if subject in ("The reader", "the reader", "I"):
        subject = ""
    elif not _type(catalog, subject):
        return None
    # The prefix must fit a Java int. A zero result may allow several widths.
    number = int(value[1])
    widths = frozenset(i for i in range(1, min(len(digits), 11)) if int(digits[:i]) == number)
    if not widths or number > 2**31 - 1:
        return None
    unit = _UNITS.get(value[2], _root(value[2]))
    observed = _Observation(subject, widths, marker, unit)
    attempts = " ".join(map(_root, setting.split()))
    return _Request(target, "reader", attempts, "digit", len(digits), "", result, observed)


def _request(catalog: FileCatalog, query: str) -> _Request | None:
    if not (pair := paired_locations(query)) or _OTHER_INTENT.search(query):
        return None
    start, end = _RETRY.fullmatch(pair.first), _DROP.fullmatch(pair.second.removeprefix("where "))
    if not start or not end:
        return _observed(catalog, pair)
    role, name, attempts = start.groups()
    if not (target := _target(catalog, name)):
        return None
    request = _Request(target, _root(role), _root(attempts), _root(end[1] or end[2]))
    if not pair.report:
        return request
    if not (report := _WIDTH.fullmatch(pair.report)):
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
        and _request(catalog, query)
        and _locations(query, paths[:2])
        and _parser() is not None
    )


class Fallback(NamedTuple):
    paths: tuple[str, str]
    owner: str
    actor: frozenset[bytes]
    attempts: frozenset[bytes]
    results: frozenset[bytes]
    unit: bytes
    field: bytes
    width: int
    settings: frozenset[tuple[bytes, bytes]]
    output: bytes
    marker: bytes

    def explains(self, ask: _Request, digest: Callable[[str], bytes]) -> bool:
        if not (report := ask.observation):
            return digest(ask.attempts) in self.attempts
        return (
            (digest(report.subject), digest(ask.attempts)) in self.settings
            and digest(report.output) == self.output
            and digest(report.marker) == self.marker
            and self.width in report.widths
        )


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
        and digest(ask.unit) == site.unit
        and (not ask.field or digest(ask.field) == site.field)
        and (not ask.result or digest(ask.result) in site.results)
        and (not ask.amount or ask.amount > site.width)
        and site.explains(ask, digest)
    ]
    return _locations(query, pairs[0]) if len(pairs) == 1 else ()


class _Class(NamedTuple):
    node: Node
    imports: dict[str, str]
    methods: dict[str, Node]
    package: str


def _name(node: Node) -> str:
    return _text(node.child_by_field_name("name"))


def _body(node: Node) -> list[Node]:
    return _statements(node.child_by_field_name("body"))


def _declaration(root: Node) -> tuple[Node, str, dict[str, str]] | None:
    """Resolve simple names only in a single declaration with explicit imports."""
    imports = {"String": "java.lang.String"}
    types = []
    package = ""
    for item in _statements(root):
        if item.type == "import_declaration":
            match = re.fullmatch(r"import ([\w.]+\.(\w+));", _text(item))
            if not match or match[2] in imports or match[2] == "Math":
                return None
            imports[match[2]] = match[1]
        elif item.type == "package_declaration":
            if package or not (scope := re.fullmatch(r"package ([\w.]+);", _text(item))):
                return None
            package = scope[1]
        else:
            types.append(item)
    if root.has_error or not package or len(types) != 1 or _name(types[0]) in imports:
        return None
    return types[0], package, imports


def _shadows(node: Node, names: set[str]) -> bool:
    return node.type == "type_parameter" and any(
        n.type == "type_identifier" and _text(n) in names for n in _statements(node)
    )


def _class(catalog: FileCatalog, root: Node, row: _Declaration) -> _Class | None:
    """Keep only unambiguous top-level methods with the exact indexed spans."""
    if not (declaration := _declaration(root)):
        return None
    cls, package, imports = declaration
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
    type_names = names | imports.keys()
    for node in _walk(cls):
        if node == cls or node.type in {"constructor_declaration", "method_invocation"}:
            continue
        if _name(node) in names or _shadows(node, type_names):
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
    return _Class(cls, imports, methods, package)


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


def _retry(loop: Node, value: str) -> tuple[str, str] | None:
    """A successful attempt returns. Only a caught failure goes on to the next attempt."""
    if loop.type == "synchronized_statement":
        body = _body(loop)
        if len(body) != 1:
            return None
        loop = body[0]
    if loop.type != "enhanced_for_statement":
        return None
    receiver = _name(loop)
    items = _text(loop.child_by_field_name("value"))
    steps = _body(loop)
    if not items.isidentifier() or not steps or steps[-1].type != "try_statement":
        return None
    call, *handlers = _statements(steps[-1])
    if not handlers or handlers[0].type != "catch_clause":
        return None
    if len(steps) == 2 and len(handlers) == 2 and handlers[1].type == "finally_clause":
        saved = re.fullmatch(rf"\w+ (\w+) = {receiver}\.\w+\(\);", _text(steps[0]))
        if not saved or not re.fullmatch(
            rf"finally\s*\{{\s*{receiver}\.\w+\({saved[1]}\);\s*\}}", _text(handlers[1])
        ):
            return None
    elif len(steps) != 1 or len(handlers) != 1:
        return None
    actions = _statements(call)
    if _body(handlers[0]) or len(actions) != 1:
        return None
    operation = _returned_call(actions[0], receiver, value)
    return (items, operation) if operation else None


def _attempt(method: Node, target: str) -> tuple[str, str, str, str] | None:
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
        return actor[1], *attempts, call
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


def _component(switch: Node, read: re.Match[str]) -> tuple[str, bool] | None:
    """A length switch can scale one clipped field into a single local."""
    if _text(switch.child_by_field_name("condition")) != f"({read['bound']} - {read['cursor']})":
        return None
    field = read["field"]
    groups = _body(switch)
    output = ""
    cases = {}
    for i, group in enumerate(groups):
        parts = _statements(group)
        if len(parts) == 3 and _text(parts[2]) == "break;":
            parts.pop()
        elif i != len(groups) - 1:
            return None
        if len(parts) != 2 or not re.fullmatch(r"case (?:0|[1-9]\d*)|default", _text(parts[0])):
            return None
        assign = re.fullmatch(
            rf"(\w+) = (0|{field}(?: \* [1-9][0-9]*|\.length\(\))?);", _text(parts[1])
        )
        label = _text(parts[0])
        if (
            not assign
            or label in cases
            or assign[1] in read.groups()
            or output not in ("", assign[1])
        ):
            return None
        output = assign[1]
        cases[label] = assign[2]
    if not any(rhs != "0" for rhs in cases.values()):
        return None
    # Only the full-width branch runs for an overlong fraction.
    selected = cases.get("case " + read["width"], cases.get("default"))
    return output, selected == field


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


class _Destination(NamedTuple):
    unit: str = ""
    marker: str = ""


def _rejects(guard: Node, condition: str) -> bool:
    rejected = _statements(guard.child_by_field_name("consequence"))
    return (
        guard.type == "if_statement"
        and _text(guard.child_by_field_name("condition")) == f"({condition})"
        and not guard.child_by_field_name("alternative")
        and len(rejected) == 1
        and rejected[0].type == "throw_statement"
    )


def _suffix(tail: list[Node], value: str, cursor: str, position: str) -> str | None:
    """An empty suffix is proved only when no further input is required."""
    steps = [
        step
        for step in tail
        if _text(step) != position
        and any(
            n.type == "throw_statement" or (n.type == "identifier" and _text(n) in {value, cursor})
            for n in _walk(step)
        )
    ]
    if not steps:
        return ""
    if _rejects(steps[0], f"{value}.length() <= {cursor}"):
        steps.pop(0)
    if len(steps) != 2 or steps[1].type != "if_statement":
        return None
    read, guard = steps
    if tail.index(guard) != tail.index(read) + 1:
        return None
    char = re.fullmatch(rf"char (\w+) = {value}\.charAt\({cursor}\);", _text(read))
    condition = _text(guard.child_by_field_name("condition"))
    if not char or not (test := re.fullmatch(rf"\({char[1]} == '(.)'\)", condition)):
        return None
    accepted = _statements(guard.child_by_field_name("consequence"))
    if accepted and re.fullmatch(r"\w+ = [\w.]+;", _text(accepted[0])):
        accepted.pop(0)
    if not accepted or _text(accepted.pop(0)) != f"{cursor} += 1;":
        return None
    # After consuming the reported marker, the cursor equals the input length.
    if accepted and (
        len(accepted) != 1 or not _rejects(accepted[0], f"{value}.length() > {cursor}")
    ):
        return None
    return test[1]


def _assembled(
    method: Node, block: Node, read: re.Match[str], output: str, position: str
) -> _Destination | None:
    """The final setter must use that component on the receiver whose result is returned."""
    tail = _after_guards(method, block, read)
    if len(tail) < 2 or not (end := re.fullmatch(r"return (\w+)\.get\w+\(\);", _text(tail[-1]))):
        return None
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
            return None
    setter = tail[-2]
    if len(tail) > 2 and position and _text(setter) == position:
        if position.startswith(obj + "."):
            return None
        setter = tail[-3]
    write = re.fullmatch(rf"{obj}\.set(\w*)\((?:([\w.]+), )?{output}\);", _text(setter))
    if not write:
        return None
    if not any(re.fullmatch(rf"\w+ {obj} = new \w+\([^;]*\);", _text(n)) for n in tail):
        return None
    for step in tail:
        for n in _walk(step):
            if _written(n) == cursor and not re.fullmatch(
                rf"{cursor} \+= (?:[0-9]+|\w+\.length\(\))", _text(n)
            ):
                return None
            if n.type != "identifier":
                continue
            name = _text(n)
            if name == output and step != setter:
                return None
            if name == value and _text(n.parent) not in (
                f"{value}.length()",
                f"{value}.charAt({cursor})",
                f"{value}.substring({cursor})",
            ):
                return None
    if bool(write[1]) == bool(write[2]):
        return _Destination()
    field = (write[2] or write[1]).rsplit(".", 1)[-1]
    marker = _suffix(tail, value, cursor, position)
    return _Destination(_root(field), marker) if marker is not None else _Destination()


def _advanced(
    method: Node, block: Node, read: re.Match[str], steps: list[Node], start: int
) -> _Destination | None:
    if block == method.child_by_field_name("body") and start != 1:
        return None
    position = _position(method, read, steps[start])
    if position is None:
        return None
    guard = block.parent
    take = _spelling(read["take"])
    numeric = (
        guard is not None
        and guard.type == "if_statement"
        and start == 1
        and _text(steps[0]) == f"{read['cursor']} += 1;"
        and re.fullmatch(
            rf"\(\w+\({read['value']}, {read['cursor']}, '\.'\)\)",
            _text(guard.child_by_field_name("condition")),
        )
        and _text(steps[start + 2]).startswith("int ")
        and len(take) == 2
        and take[0] in {_root("parse"), _root("decode"), "read"}
        and take[1] in {"int", "integer", "digit", "number", "decimal"}
    )
    steps = steps[start + 3 :]
    output = read["field"]
    if steps[0].type == "local_variable_declaration" and re.fullmatch(r"\w+ \w+;", _text(steps[0])):
        steps = steps[1:]
    if steps and steps[0].type == "switch_expression":
        if not (component := _component(steps[0], read)):
            return None
        output, unchanged = component
        numeric = numeric and unchanged
        steps = steps[1:]
    if not steps or _text(steps[0]) != f"{read['cursor']} = {read['stop']};":
        return None
    if block != method.child_by_field_name("body"):
        if len(steps) != 1 or (dest := _assembled(method, block, read, output, position)) is None:
            return None
        return dest if numeric else _Destination()
    result = _text(method.child_by_field_name("type"))
    if len(steps) == 2 and _text(steps[1]) in (
        f"return {output};",
        f"return new {result}({output});",
    ):
        return _Destination()
    return None


def _ranges(method: Node, value: str) -> Iterator[tuple[str, str, int, _Destination]]:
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
                and (dest := _advanced(method, block, read, steps, i)) is not None
            ):
                yield words[-1], _root(read["field"]), int(read["width"]), dest


def _consumed(
    cls: _Class, owner: _Declaration, name: str, result: str
) -> Iterator[tuple[str, str, int, _Destination]]:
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


def _setting_names(name: str) -> set[str]:
    words = _spelling(name)
    return {words[-1], " ".join(words)} if words else set()


def _parameters(method: Node) -> list[Node]:
    return _statements(method.child_by_field_name("parameters"))


def _configured(ctor: Node, items: str) -> tuple[int, str] | None:
    """Keep a constructor parameter only if it populates the live collection."""
    add = re.compile(rf"{items}\.add\(new \w+\((\w+)(?:, [\w.]+)*\)\);")
    names = {m[1] for step in _body(ctor) if (m := add.fullmatch(_text(step)))}
    if len(names) != 1:
        return None
    for n in _walk(ctor):
        if _written(n) in names or n.type in {"throw_statement", "return_statement"}:
            return None
        if n.type != "identifier" or _text(n) != items:
            continue
        # No shadowing, reassignment, clearing or escape through another reference.
        call = n.parent
        if (
            not call
            or call.child_by_field_name("object") != n
            or not add.fullmatch(_text(call.parent))
        ):
            return None
    for i, param in enumerate(_parameters(ctor)):
        if _name(param) in names and _text(param.child_by_field_name("type")) == "String":
            return i, _name(param)
    return None


def _factory_inputs(
    catalog: FileCatalog,
    sources: Mapping[str, str],
    parser: Parser,
    cls: _Class,
    imports: set[str],
    budget: int,
) -> dict[str, str]:
    """A returned factory can name the reader in its single interface method."""
    inputs = {}
    results = {
        _text(m.child_by_field_name("type"))
        for m in _walk(cls.node)
        if m.type == "method_declaration"
    }
    owner = _name(cls.node)
    outputs = {owner: f"{cls.package}.{owner}"}
    if base := cls.node.child_by_field_name("superclass"):
        parent = _text(base).removeprefix("extends ").partition("<")[0]
        outputs[parent] = cls.imports[parent]
    for name in results & imports:
        row = _type(catalog, name)
        if not row or row.kind != "interface":
            continue
        text = sources[row.path].encode()
        budget -= len(text)
        if budget < 0 or len(text) > _MAX_FILE or b"\\u" in text:
            return {}
        if not (declaration := _declaration(parser.parse(text).root_node)):
            continue
        interface, package, bindings = declaration
        if (
            interface.type != "interface_declaration"
            or _name(interface) != name
            or not _matches_span(interface, row)
        ):
            continue
        methods = _body(interface)
        if len(methods) != 1 or methods[0].type != "method_declaration":
            continue
        method = methods[0]
        if method.child_by_field_name("body") or not (params := _parameters(method)):
            continue
        declared = [
            d
            for d in catalog._owners.get(_name(method), ())
            if d.qualified == row.qualified + "." + _name(method)
        ]
        if (
            len(declared) != 1
            or declared[0].kind != "function"
            or declared[0].tier != "treesitter"
            or declared[0].path != row.path
            or not _matches_span(method, declared[0])
        ):
            continue
        reader = _text(params[0].child_by_field_name("type"))
        output = _text(method.child_by_field_name("type")).partition("<")[0]
        if (
            reader in imports
            and bindings.get(reader, f"{package}.{reader}") == cls.imports[reader]
            and bindings.get(output, f"{package}.{output}") == outputs.get(output)
            and not any(_shadows(n, {reader, output}) for n in _walk(interface))
        ):
            inputs[name] = reader
    return inputs


def _forwarded(method: Node, wrapper: str, owner: str, result: str) -> bool:
    """A local wrapper must pass the configured instance to the returned factory."""
    if not method.parent:
        return False
    methods = [n for n in _statements(method.parent) if _name(n) == wrapper]
    if len(methods) != 1 or _text(methods[0].child_by_field_name("type")) != result:
        return False
    args, steps = _parameters(methods[0]), _body(methods[0])
    return bool(
        len(args) == len(steps) == 1
        and _text(args[0].child_by_field_name("type")).partition("<")[0] == owner
        and re.fullmatch(rf"return \w+\.\w+\((?:[\w.]+, )*{_name(args[0])}\);", _text(steps[0]))
    )


def _settings(
    cls: _Class,
    items: str,
    imports: set[str],
    factories: Mapping[str, str],
) -> Iterator[tuple[str, str]]:
    """Only a constructor and callers of that overload share a setting."""
    owner = _name(cls.node)
    ctors = [n for n in _body(cls.node) if n.type == "constructor_declaration"]
    arities = Counter(len(_parameters(n)) for n in ctors)
    configured = {}
    for ctor in ctors:
        if not (setting := _configured(ctor, items)):
            continue
        index, pattern = setting
        params = _parameters(ctor)
        settings = _setting_names(items) | _setting_names(pattern)
        reader = _text(params[0].child_by_field_name("type"))
        for subject in {"", owner} | ({reader} & imports):
            for name in settings:
                yield subject, name
        if arities[len(params)] == 1:
            configured[len(params)] = index, settings

    for method in _walk(cls.node):
        if method.type != "method_declaration" or not (params := _parameters(method)):
            continue
        body = _body(method)
        if len(body) != 1 or not (
            call := re.fullmatch(
                rf"return (?:(\w+)\()?new {owner}(?:<>)?\((\w+(?:, \w+)*)\)(?(1)\));",
                _text(body[0]),
            )
        ):
            continue
        args = call[2].split(", ")
        if len(args) not in configured:
            continue
        index, settings = configured[len(args)]
        if not any(_text(n) == f"String {args[index]}" for n in params):
            continue
        result = _text(method.child_by_field_name("type"))
        if call[1]:
            if result not in factories or not _forwarded(method, call[1], owner, result):
                continue
            reader = factories[result]
        else:
            reader = _text(params[0].child_by_field_name("type"))
            if result != owner or reader not in imports:
                continue
        for name in settings:
            yield reader, name


def _sites(
    catalog: FileCatalog,
    sources: Mapping[str, str],
    parser: Parser,
    root: Node,
    caller: _Declaration,
    target: _Declaration,
    budget: int,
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
        actor, attempts, primary, operation = via
        parsers = _root("parse") in _parts(primary) & _parts(operation)
        settings: frozenset[tuple[bytes, bytes]] = frozenset()
        if parsers:
            factories = _factory_inputs(catalog, sources, parser, cls, imports, budget)
            settings = frozenset(
                (digest(reader), digest(setting))
                for reader, setting in _settings(cls, attempts, imports, factories)
            )
        for unit, field, width, dest in _consumed(helper, target, operation, result):
            yield Fallback(
                (caller.path, target.path),
                target.name,
                frozenset(map(digest, _parts(actor))),
                frozenset(map(digest, _parts(attempts))),
                frozenset(map(digest, (result, cls.imports[result]))),
                digest(unit),
                digest(field),
                width,
                settings if dest.unit else frozenset(),
                digest(dest.unit),
                digest(dest.marker),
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
    budget = _BUDGET - inherited - sum(len(text.encode()) for text in files)
    if (
        any(len(text.encode()) > _MAX_FILE or "\\u" in text for text in files)
        or budget < 0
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
        for site in _sites(
            catalog, sources, parser, roots[path], owner, target, budget // len(routes), digest
        )
    )

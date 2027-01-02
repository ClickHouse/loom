"""Follow normalized options through a wrapper that renames fields for a worker."""

from __future__ import annotations

import re
from collections import Counter
from typing import Any, NamedTuple

from server.code.app.search.java_members import _request
from server.code.app.search.priors import is_generated_file
from server.code.app.search.result_windows import CompactLines, ResultWindow, WorkerWindow
from server.code.app.search.script_evidence import (
    _CALL,
    _MAX_BODY,
    _MAX_UNITS,
    _children,
    _only,
    _production,
    parse_script,
)
from server.code.app.search.script_factories import _checked, factory_declaration
from server.code.app.search.script_options import (
    _checks_named_call,
    _checks_table,
    _Function,
    _option_names,
    _table_fields,
)
from server.code.app.search.state import _FIRST_PAGE, _POOL_KEEP, _SearchState
from server.code.domain.anchor import bare_name, unnumbered
from server.code.domain.extract.tree_walk import named_descendants
from server.code.domain.extract.ts_call_sites import _FUNCTIONS
from server.code.domain.units import CodeUnit

_EXITS = {"return_statement", "throw_statement"}
_CONTROL_FLOW = _EXITS | {
    "break_statement",
    "continue_statement",
    "do_statement",
    "for_in_statement",
    "for_statement",
    "while_statement",
}
_SHORTHAND = {"shorthand_property_identifier", "shorthand_property_identifier_pattern"}
_LOCAL_NAMES = {"identifier", *_SHORTHAND}
# Object literals inherit these members even when the caller omits them.
_INHERITED = {
    b"constructor",
    b"toString",
    b"toLocaleString",
    b"valueOf",
    b"hasOwnProperty",
    b"propertyIsEnumerable",
    b"isPrototypeOf",
}


class Projection(NamedTuple):
    selected: tuple[int, ...]
    windows: dict[str, ResultWindow]
    request: str


class ValidationLines(frozenset[int]):
    """The defaults table can replace assignments only on pages that show it."""

    without_table: frozenset[int]


class _Argument(NamedTuple):
    position: int
    keys: set[bytes]
    start: int
    normalized: set[bytes]


def _member_read(site: Any) -> bool:
    member = site.parent
    if member.type != "member_expression" or member.child_by_field_name("object") != site:
        return False
    # Calling a method passes the object as its receiver.
    while member.parent.type == "parenthesized_expression":
        member = member.parent
    return bool(member.parent.child_by_field_name("function") != member)


def _controls_flow(step: Any) -> bool:
    """Iteration can throw on a missing option or prevent the worker from running."""
    pending = [step]
    while pending:
        node = pending.pop()
        if node.type in _CONTROL_FLOW:
            return True
        if node.type not in _FUNCTIONS:
            pending.extend(_children(node))
    return False


def _dependencies(nodes: list[Any], roots: set[Any], shared: set[bytes]) -> set[Any]:
    """Keep assignments of a local with the statements that use it."""
    references: dict[bytes, list[Any]] = {}
    for node in nodes:
        for ref in named_descendants(node):
            if ref.type in _LOCAL_NAMES and ref.text not in shared:
                references.setdefault(ref.text, []).append(node)
    pending = list(roots)
    while pending:
        for ref in named_descendants(pending.pop()):
            if ref.type in _LOCAL_NAMES:
                for node in references.pop(ref.text, ()):
                    if node not in roots:
                        roots.add(node)
                        pending.append(node)
    return roots


class _Procedure(NamedTuple):
    function: _Function
    params: list[Any]
    start: int

    def uses(self, binding: Any, *, properties: set[bytes] | None = None) -> list[Any]:
        from server.code.app.search.continued_hit import _write

        name = binding.child_by_field_name("name") or binding
        calls = self.function.calls
        uses = []
        for site in calls._occurrences(name.text) or []:
            if site.type in _SHORTHAND:
                return []
            if site.type != "identifier" or site == name:
                continue
            if _write(site):
                return []
            if properties is not None:
                if not _member_read(site):
                    return []
                # A callback can capture the options. Keep its fields even
                # when the local binding check stops at the function boundary.
                properties.add(site.parent.child_by_field_name("property").text)
            if calls._binding(site) != binding:
                if properties is not None:
                    continue
                return []
            uses.append(site)
        return uses

    def steps(self) -> list[Any]:
        return _children(self.function.body)


def _procedure(unit: CodeUnit, *, export: bool = False) -> _Procedure | None:
    parsed = factory_declaration(unit, [])
    if not parsed:
        return None
    node, calls, first = parsed
    declaration = _only(node)
    if not declaration:
        return None
    if export:
        if (
            declaration.type != "assignment_expression"
            or declaration.child_by_field_name("left").text != b"module.exports"
            or declaration.children[1].type != "="
        ):
            return None
        fn = declaration.child_by_field_name("right")
    else:
        if (
            declaration.type != "variable_declarator"
            or declaration.child_by_field_name("name").text != bare_name(unit.symbol).encode()
        ):
            return None
        fn = declaration.child_by_field_name("value")
    if not fn or fn.type != "function_expression" or any(c.type == "async" for c in fn.children):
        return None
    params = _children(fn.child_by_field_name("parameters"))
    if (
        not params
        or any(p.type != "identifier" for p in params)
        or len({p.text for p in params}) != len(params)
        or any(n.type == "identifier" and n.text == b"arguments" for n in named_descendants(fn))
    ):
        return None
    return _Procedure(_Function(fn.child_by_field_name("body"), calls, export), params, first)


def _projected_keys(declaration: Any, source: list[Any], fields: set[bytes]) -> set[bytes]:
    value = declaration.child_by_field_name("value")
    if not value or value.type != "object":
        return set()
    mapped: dict[bytes, bytes] = {}
    for pair in _children(value):
        key = pair.child_by_field_name("key")
        member = pair.child_by_field_name("value")
        if (
            pair.type != "pair"
            or not key
            or key.type != "property_identifier"
            or key.text in mapped
            or not member
            or member.type != "member_expression"
            or member.child_by_field_name("object") not in source
        ):
            return set()
        mapped[key.text] = member.child_by_field_name("property").text
    if not fields <= set(mapped.values()):
        return set()
    return {key for key, field in mapped.items() if field in fields}


def _declared_for_assignment(fn: _Procedure, step: Any) -> bool:
    """A bare declaration matters when the first use reads its initial value."""
    if (
        step.type not in {"variable_declaration", "lexical_declaration"}
        or not (item := _only(step))
        or item.type != "variable_declarator"
        or item.child_by_field_name("value")
        or (name := item.child_by_field_name("name")).type != "identifier"
    ):
        return False
    uses = [
        site
        for site in fn.function.calls._occurrences(name.text) or []
        if site != name and site.type in _LOCAL_NAMES
    ]
    if not uses:
        return False
    assignment = uses[0].parent
    # A branch can skip the write. Its right side can also read the initial value.
    return bool(
        assignment.type == "assignment_expression"
        and assignment.child_by_field_name("left") == uses[0]
        and assignment.parent.type == "expression_statement"
        and assignment.parent.parent == fn.function.body
        and step.end_byte <= assignment.start_byte
        and (len(uses) == 1 or uses[1].start_byte >= assignment.end_byte)
    )


def _first_effect(wrapper: _Procedure, binding: Any) -> int:
    """Keep input aliases with any writes or returns that use them."""
    for step in wrapper.steps():
        if _only(step) != binding and not _declared_for_assignment(wrapper, step):
            return wrapper.start + int(step.start_point[0])
    return wrapper.start


def _argument(
    wrapper: _Procedure, validator: str, worker: str, fields: set[bytes]
) -> _Argument | None:
    checks = wrapper.function.arguments(validator)
    calls = wrapper.function.arguments(worker)
    if len(checks) != 1 or len(calls) != 1:
        return None
    params = wrapper.params
    arg = _only(checks[0])
    binding = checks[0].parent.parent
    normalized: set[bytes] = set()
    if (
        len(params) != 2
        or not arg
        or wrapper.uses(params[-1]) != [arg]
        or binding.type != "variable_declarator"
        or binding.parent.parent != wrapper.function.body
        or not (source := wrapper.uses(binding, properties=normalized))
    ):
        return None
    if binding.child_by_field_name("name").type != "identifier":
        return None
    matches = []
    for i, actual in enumerate(_children(calls[0])):
        if actual.type == "spread_element":
            return None
        if actual.type != "identifier":
            continue
        local = wrapper.function.calls._binding(actual)
        if (
            local
            and local.type == "variable_declarator"
            and local.parent.parent == wrapper.function.body
            and binding.end_byte < local.start_byte < calls[0].start_byte
            and (keys := _projected_keys(local, source, fields))
            and wrapper.uses(local) == [actual]
        ):
            matches.append(_Argument(i, keys, _first_effect(wrapper, binding), normalized))
    return matches[0] if len(matches) == 1 else None


def _can_exit(branch: Any) -> bool:
    """A return inside a nested callback cannot finish the recursive worker."""
    pending = [branch]
    while pending:
        part = pending.pop()
        if part.type in _FUNCTIONS:
            continue
        if part.type in _EXITS:
            return True
        pending.extend(_children(part))
    return False


def _last_alternative(steps: list[Any], recursion: int | None) -> tuple[Any, Any | None]:
    last = steps[0]
    setup = False
    optional = False
    for stmt in steps[1:]:
        if recursion is not None:
            if stmt.end_byte > recursion:
                break
            if stmt.type in {"variable_declaration", "lexical_declaration"}:
                setup = True
                continue
            if stmt.type == "expression_statement":
                # Include intervening effects only if another guard or exit follows.
                continue
            if stmt.type not in _EXITS:
                if stmt.type != "if_statement":
                    break
                if setup and not _can_exit(stmt):
                    # A conditional write may set up recursion or feed a
                    # later exit. Only the latter warrants a longer excerpt.
                    optional = True
                    continue
                setup = False
        if optional:
            return last, stmt
        last = stmt
        if stmt.type in _EXITS:
            break
    return last, None


def _branch(fn: _Procedure, index: int, fields: set[bytes]) -> ResultWindow | None:
    """Keep adjacent alternatives after the test, including their return statements."""
    from server.code.app.search.continued_hit import _condition

    if index >= len(fn.params):
        return None
    matches: dict[Any, set[bytes]] = {}
    uses = fn.uses(fn.params[index])
    for site in uses:
        read = site.parent
        if (
            read.type == "member_expression"
            and read.child_by_field_name("object") == site
            and (key := read.child_by_field_name("property").text) in fields
            and (test := _condition(site))
        ):
            matches.setdefault(test.parent, set()).add(key)
    steps = fn.steps()
    choices = [i for i, step in enumerate(steps) if matches.get(step) == fields]
    if len(choices) != 1:
        return None
    step = steps[choices[0]]
    forwarded = [s for s in uses if not _member_read(s)]
    if forwarded:
        # Stop at the scalar alternatives only for a recursive descent.
        name = fn.function.body.parent.child_by_field_name("name")
        if not name or any(
            s.parent.type != "arguments"
            or s.parent.parent.type != "call_expression"
            or s.parent.parent.child_by_field_name("function").text != name.text
            or _children(s.parent).index(s) != index
            for s in forwarded
        ):
            return None
    recursion = min((site.start_byte for site in forwarded), default=None)
    if recursion is not None and recursion < step.end_byte:
        return None
    branch = step.child_by_field_name("consequence")
    statements = _children(branch) if branch.type == "statement_block" else [branch]
    if not statements or statements[-1].type != "return_statement":
        return None
    last, extra = _last_alternative(steps[choices[0] :], recursion)
    start = steps[0].start_point[0]
    end = last.end_point[0]
    initial = _worker_range(fn, start, end)
    if extra and extra.end_point[0] > end:
        return WorkerWindow(initial, _worker_range(fn, start, extra.end_point[0]))
    return initial


def _worker_range(fn: _Procedure, start: int, end: int) -> tuple[int, int] | CompactLines:
    # A long comment can crowd out the decision. Number every line
    # when leaving gaps, including one before a recursive call.
    rows = fn.function.body.text.split(b"\n")
    offset = fn.function.body.start_point[0]
    comments = {
        n.start_point[0]
        for n in named_descendants(fn.function.body)
        if n.type == "comment"
        and n.text.startswith(b"//")
        and start <= n.start_point[0] <= end
        and rows[n.start_point[0] - offset].strip() == n.text.strip()
    }
    if comments:
        # A blank line or indentation can be part of a literal. Keep
        # consecutive source in that case, including any nested comments.
        if any(
            n.type in {"string", "template_string", "jsx_element", "jsx_fragment", "jsx_text"}
            and n.start_point[0] != n.end_point[0]
            for n in named_descendants(fn.function.body)
        ):
            return fn.start + start, fn.start + end
        return CompactLines(
            fn.start + i
            for i in range(start, end + 1)
            if i not in comments and rows[i - offset].strip()
        )
    return fn.start + start, fn.start + end


def _literal_options(path: str, literal: str, fields: set[bytes]) -> bool:
    """A spread or a computed key can supply an option absent from the question."""
    tree = parse_script(path, f"({literal})".encode())
    if not tree or tree.root_node.has_error:
        return False
    obj = _only(_only(_only(tree.root_node)))
    if not obj or obj.type != "object":
        return False
    keys = []
    for pair in _children(obj):
        if pair.type != "pair" or pair.child_by_field_name("value").type not in {
            "true",
            "false",
            "number",
            "null",
            "string",
        }:
            return False
        keys.append(pair.child_by_field_name("key").text.strip(b"'\""))
    return len(keys) == len(fields) and set(keys) == fields


def _absent_test(test: Any, reads: set[Any], mentioned: set[bytes]) -> bool | None:
    """A known true test can precede a known false test in a conjunction."""
    if test and test.type == "binary_expression":
        left = test.child_by_field_name("left")
        op = test.child_by_field_name("operator").type
        right = test.child_by_field_name("right")
        if op == "!==" and right.type == "null" and left in reads:
            return True if _absent_test(left, reads, mentioned) is False else None
        if op not in {"!==", "!="} or right.text not in {b"'undefined'", b'"undefined"'}:
            return None
        if left.type != "unary_expression" or left.child_by_field_name("operator").type != "typeof":
            return None
        test = left.child_by_field_name("argument")
    if test not in reads:
        return None
    key = test.child_by_field_name("property").text
    return (
        False
        if key not in mentioned and key not in _INHERITED and not key.startswith(b"_")
        else None
    )


def _absent_guard(step: Any, reads: set[Any], mentioned: set[bytes], param: bytes) -> bool:
    """Only skip a branch when its test must fail on the supplied object."""
    if step.type != "if_statement" or step.child_by_field_name("alternative"):
        return False
    test = _only(step.child_by_field_name("condition"))
    # The exported wrapper passes the supplied object literal directly.
    if (
        test
        and test.type == "unary_expression"
        and test.child_by_field_name("operator").type == "!"
        and test.child_by_field_name("argument").text == param
    ):
        return True
    terms = []
    while (
        test
        and test.type == "binary_expression"
        and test.child_by_field_name("operator").type == "&&"
    ):
        terms.append(test.child_by_field_name("right"))
        test = test.child_by_field_name("left")
    for part in (test, *reversed(terms)):
        if (value := _absent_test(part, reads, mentioned)) is not True:
            return value is False
    return False


def _table_value(
    fn: _Procedure, value: Any, reads: set[Any], mentioned: set[bytes], default: bytes
) -> bool:
    """A literal without the tested property selects the same key from the table."""
    if value.type == "identifier":
        binding = fn.function.calls._binding(value)
        if (
            not binding
            or binding.type != "variable_declarator"
            or binding.parent.parent != fn.function.body
            or binding.child_by_field_name("name").type != "identifier"
            or fn.uses(binding) != [value]
            or not (value := binding.child_by_field_name("value"))
        ):
            return False
    while value.type == "ternary_expression":
        test = value.child_by_field_name("condition")
        if test.type != "binary_expression" or test.child_by_field_name("operator").type != "===":
            return False
        left = test.child_by_field_name("left")
        right = test.child_by_field_name("right")
        if (
            left.type == "unary_expression"
            and left.child_by_field_name("operator").type == "typeof"
            and left.child_by_field_name("argument") in reads
            and _absent_test(left.child_by_field_name("argument"), reads, mentioned) is False
            and right.type == "string"
            and re.fullmatch(rb"""['"]\w+['"]""", right.text)
        ):
            present = right.text[1:-1] == b"undefined"
        elif (
            left in reads
            and _absent_test(left, reads, mentioned) is False
            and right.type in {"true", "false"}
        ):
            present = False
        else:
            return False
        value = value.child_by_field_name("consequence" if present else "alternative")
    if (
        value.type == "binary_expression"
        and value.child_by_field_name("operator").type == "||"
        and value.child_by_field_name("left") in reads
        and _absent_test(value.child_by_field_name("left"), reads, mentioned) is False
    ):
        value = value.child_by_field_name("right")
    return bool(value.type == "member_expression" and value.text == default)


def _false_defaults(table: CodeUnit) -> set[bytes]:
    """Only literal properties before a possible nested body in the outline."""
    opening = re.match(r"\s*(?:var|const|let)\s+\w+\s*=\s*\{", table.body)
    if not opening or "..." in table.body or re.search(r"[,{]\s*\[", table.body):
        return set()
    simple = re.compile(r"""\s*(\w+)\s*:\s*(true|false|null|[0-9]+|'[\w -]*'|"[\w -]*")\s*,""")
    pos = opening.end()
    fields = set()
    words = Counter(re.findall(r"\w+", table.body))
    while match := simple.match(table.body, pos):
        if match[2] == "false" and words[match[1]] == 1:
            fields.add(match[1].encode())
        pos = match.end()
    return fields


def _may_have_effect(fn: _Procedure, node: Any, reads: set[Any], defaults: bytes) -> bool:
    from server.code.app.search.continued_hit import _write

    # Reading a missing option is safe. Reading another property from
    # its value, including through a local or destructuring, can throw.
    for part in named_descendants(node):
        # The wrapper or worker can read a module variable set by the validator.
        if part.type == "identifier" and _write(part) and fn.function.calls._binding(part) is None:
            return True
        if part.type in {
            "call_expression",
            "new_expression",
            "subscript_expression",
            "object_pattern",
            "array_pattern",
            "spread_element",
        }:
            return True
        if (
            part.type == "member_expression"
            and part not in reads
            and part.child_by_field_name("object").text != defaults
        ):
            return True
        if part.type == "binary_expression" and part.child_by_field_name("operator").type in {
            "in",
            "instanceof",
        }:
            return True
    return False


def _validation_lines(
    fn: _Procedure,
    steps: list[Any],
    result: Any,
    reads: set[Any],
    mentioned: set[bytes],
    normalized: set[bytes],
    table: CodeUnit,
) -> frozenset[int]:
    # Keep references to a follow-up option even when the output key was renamed.
    wanted = {r for r in reads if r.child_by_field_name("property").text in mentioned}
    kept = set()
    from_table = set()
    defaults = bare_name(table.symbol).encode()
    declared = {key.encode() for key in _table_fields(table)}
    disabled = _false_defaults(table)
    shared = {fn.params[0].text, defaults}
    nodes = []
    for node in [*steps[:-1], *_children(result)]:
        if _declared_for_assignment(fn, node):
            continue
        if _absent_guard(node, reads, mentioned, fn.params[0].text):
            # A skipped branch can still introduce a function-scoped name.
            # Let a later read pull in its declaration through _dependencies.
            if any(
                n.type
                in {
                    "variable_declaration",
                    "for_in_statement",
                    "function_declaration",
                    "generator_function_declaration",
                }
                for n in named_descendants(node)
            ):
                nodes.append(node)
            continue
        nodes.append(node)
        pair = node.type == "pair"
        if pair:
            key = node.child_by_field_name("key").text
            value = node.child_by_field_name("value")
            if key in normalized and key not in mentioned and key in declared:
                flag = (
                    key in disabled
                    and value.type == "unary_expression"
                    and value.text == b"!!" + fn.params[0].text + b"." + key
                    and _absent_test(
                        value.child_by_field_name("argument").child_by_field_name("argument"),
                        reads,
                        mentioned,
                    )
                    is False
                )
                if flag or _table_value(fn, value, reads, mentioned, defaults + b"." + key):
                    from_table.add(node)
        if (
            (pair and key in mentioned | normalized and node not in from_table)
            or (not pair and _controls_flow(node))
            or _may_have_effect(fn, node, reads, defaults)
            or any(node.start_byte <= r.start_byte < node.end_byte for r in wanted)
        ):
            kept.add(node)
    _dependencies(nodes, kept, shared)
    lines = set(range(fn.function.body.start_point[0] + 1))
    lines.update(range(steps[-1].start_point[0], result.start_point[0] + 1))

    def numbered(selected: set[Any]) -> frozenset[int]:
        visible = lines.copy()
        # Keep the closing braces with a complete return object. A partial
        # list needs only the numbered fields and their assignments.
        if all(pair in selected for pair in _children(result)):
            visible.update(range(result.end_point[0], fn.function.body.end_point[0] + 1))
        for node in selected:
            visible.update(range(node.start_point[0], node.end_point[0] + 1))
        return frozenset(fn.start + n for n in visible)

    if from_table <= kept:
        return numbered(kept)
    checks = ValidationLines(numbered(kept))
    checks.without_table = numbered(_dependencies(nodes, kept | from_table, shared))
    return checks


def _reads_defaults(fn: _Procedure, defaults: bytes) -> bool:
    """A preview can substitute the table only while its values stay unchanged."""
    from server.code.app.search.continued_hit import _write

    calls = fn.function.calls
    returned = False
    for ref in calls._occurrences(defaults) or []:
        if ref.type in _SHORTHAND:
            return False
        if ref.type != "identifier":
            continue
        if calls._binding(ref) is not None:
            return False
        if ref.parent.type == "return_statement":
            returned = True
        elif not _member_read(ref) or _write(ref):
            return False
    return returned


def _validation(
    fn: _Procedure,
    fields: set[bytes],
    table: CodeUnit,
    mentioned: set[bytes],
    normalized: set[bytes],
) -> frozenset[int] | None:
    defaults = bare_name(table.symbol)
    steps = fn.steps()
    if len(fn.params) != 1 or not steps or steps[-1].type != "return_statement":
        return None
    result = _only(steps[-1])
    if not result or result.type != "object" or any(p.type != "pair" for p in _children(result)):
        return None
    keys = [p.child_by_field_name("key") for p in _children(result)]
    if any(not k or k.type != "property_identifier" for k in keys):
        return None
    returned = {k.text for k in keys}
    if len(keys) != len(returned) or not fields <= returned:
        return None
    if not _reads_defaults(fn, defaults.encode()):
        return None
    reads = set()
    for site in fn.uses(fn.params[0]):
        if _member_read(site):
            reads.add(site.parent)
            continue
        parent = site.parent
        if parent.type == "unary_expression" and parent.child_by_field_name("operator").type in {
            "!",
            "typeof",
        }:
            continue
        if (
            parent.type == "binary_expression"
            and parent.child_by_field_name("operator").type == "in"
            and parent.child_by_field_name("right") == site
        ):
            continue
        return None
    if not any(
        r.start_byte < steps[-1].start_byte and r.child_by_field_name("property").text in fields
        for r in reads
    ):
        return None
    return _validation_lines(fn, steps, result, reads, mentioned, normalized, table)


def _verify(
    ranked: list[CodeUnit],
    selected: tuple[int, ...],
    fields: set[str],
    request: str,
    literal: str,
    query: str,
) -> Projection | tuple[()]:
    entry, worker, wrapper, table = (ranked[i] for i in selected)
    names = {key.encode() for key in fields}
    if not _literal_options(entry.path, literal, names):
        return ()
    exported = _procedure(wrapper, export=True)
    if not exported or not (
        link := _argument(exported, bare_name(entry.symbol), bare_name(worker.symbol), names)
    ):
        return ()
    run = _procedure(worker)
    if not run or not (decision := _branch(run, link.position, link.keys)):
        return ()
    check = _procedure(entry)
    mentioned = {word.encode() for word in re.findall(r"[\w$]+", query)}
    if not check or not (guards := _validation(check, names, table, mentioned, link.normalized)):
        return ()
    return Projection(
        selected,
        {
            worker.unit_id: decision,
            wrapper.unit_id: (link.start, wrapper.end_line),
            entry.unit_id: guards,
        },
        request,
    )


async def select_projection(
    st: _SearchState, ranked: list[CodeUnit], query: str, hidden: list[CodeUnit]
) -> Projection | tuple[()]:
    """Keep both outcomes when a package validates supplied options before using them."""
    from server.code.app.search.function_question import asks_for_behavior_source, group_subject

    first = ranked[0]
    if (
        st.definition_rows
        or st.result.path_prefix
        or len(ranked) + len(hidden) > _MAX_UNITS
        or len(query) > 2048
        or query.count("(") != 1
        or query.count(")") != 1
        or not query.endswith("?")
        or not _production(first)
        or is_generated_file(first.path)
        or not (call := _CALL.search(query))
        or not call[1]
        or not asks_for_behavior_source(query)
        or not (request := _request(query))
        or not asks_for_behavior_source(request)
        or not (args := re.fullmatch(r"\s*(?:[\w$]+|\{[^{}]*\})\s*,\s*(\{[^{}]*\})\s*", call[3]))
    ):
        return ()
    fields = _option_names(args[1])
    if not 2 <= len(fields) <= 8 or not _checks_table(first, fields):
        return ()
    scope = first.symbol.rpartition("::")[0]
    worker = call[2]
    if first.path.rsplit("/", 1)[-1].rsplit(".", 1)[0] != worker:
        return ()
    same = [(i, u) for i, u in enumerate(ranked[:_POOL_KEEP]) if u.path == first.path]
    runs = [i for i, u in same if u.symbol == f"{scope}::{worker}"]
    exports = [i for i, u in same if u.symbol == f"{scope}::default"]
    tables = [i for i, u in same if u.kind == "class_skeleton" and fields <= _table_fields(u)]
    if not len(runs) == len(exports) == len(tables) == 1:
        return ()
    selected = (0, runs[0], exports[0], tables[0])
    group = [ranked[i] for i in selected]
    names = {u.symbol for u in group}
    table = group[-1]
    declaration = re.match(r"\s*(?:const|let|var)\s+(\w+)\s*=", table.body)
    all_units = [*ranked, *hidden]
    if (
        len(names) != len(selected)
        or not declaration
        or declaration[1] != bare_name(table.symbol)
        or any(u.namespace for u in hidden)
        or any(
            u.via != "both" or u.elided or u.namespace or not 0 < len(u.body) <= _MAX_BODY
            for u in group
        )
        or sum(u.path == first.path and unnumbered(u.symbol) in names for u in all_units)
        != len(selected)
        or not group_subject(query, ranked[:_FIRST_PAGE], tuple(u.unit_id for u in group))
        or not _checks_named_call([(u, 0.0) for u in all_units], first, {worker}, query, fields)
    ):
        return ()
    return await _checked(
        st, lambda: _verify(ranked, selected, fields, request, args[1], query), "script options"
    )

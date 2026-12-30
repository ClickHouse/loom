"""Connect a displayed Go struct to a default check that returns a reported error."""

from __future__ import annotations

import re
from collections.abc import Mapping
from typing import TYPE_CHECKING, Any

from loom.file_candidate_lines import verified_pair
from loom.file_linked_preview import Assessment, _questions
from loom.file_options import (
    _body,
    _child,
    _fields,
    _imports,
    _items,
    _nodes,
    _rebound,
    _receiver,
    _receiver_type,
    _text,
    go_loader,
    go_variants,
)
from loom.file_passage_terms import _parts
from loom.file_selection import LinkedPair, _locations, _ordered_anchors, _spelling
from loom.file_sources import _claimed
from loom.pointers import _TEST_PATH

if TYPE_CHECKING:
    from tree_sitter import Node

    from loom.file_catalog import _Declaration
    from loom.file_options import _Decl


_ROLES = "check validator validation callback rule guard policy"
_CONTRAST = re.compile(r"\b(?:but|yet|whereas|while|unlike|however|instead)\b")
_COMPARISON = frozenset(
    _parts(
        "differ differently difference distinguish separate contrast treat handle behave "
        "reject fail accept allow pass permit one another cases inputs levels situations "
        "conditions contexts results outcomes groups"
    )
)


def _request(query: str) -> tuple[set[str], set[str]] | None:
    parts = _questions(query)
    if not parts or _ordered_anchors(query):
        return None
    report = query.partition(parts[0])[0].lower()
    first, second = (part.lower() for part in parts)
    roles = set(_ROLES.split()).intersection(re.findall("[a-z]+", first))
    words, observed = set(_parts(first)), set(_parts(report))
    if (
        not _CONTRAST.search(report)
        or len(roles) != 1
        or not re.search(r"\b(?:default|fallback)\b", first)
        or not re.search(
            r"\b(?:uses?|used|run|runs|invoke[sd]?|call(?:s|ed)?|appl(?:y|ies|ied)|chosen|selected)\b",
            first,
        )
        or not re.match(r"(?:why|how) ", second)
        or not (roles.intersection(second.split()) or "it" in second.split())
        or not (
            _CONTRAST.search(second)
            or re.search(
                r"\b(?:differ(?:s|ence|ent|ently)?|distinguish(?:es)?|separate[sd]?|contrast)\b",
                second,
            )
        )
        or set(_parts(second)) - words - observed - _COMPARISON
    ):
        return None
    return words, observed


def _callback(root: Node, row: _Declaration) -> Node | None:
    # The shared Go loader checks structs and routines. Check the named
    # function type from the same tree, excluding aliases and type groups.
    matches = [
        spec
        for node in _items(root)
        if node.type == "type_declaration"
        for spec in _items(node)
        if _child(spec, "name") == row.name
    ]
    if len(matches) != 1:
        return None
    spec = matches[0]
    fn = spec.child_by_field_name("type")
    if (
        spec.type == "type_spec"
        and spec.parent
        and len(_items(spec.parent)) == 1
        and spec.start_point.row + 1 == row.start
        and spec.end_point.row + 1 == row.end
        and not spec.child_by_field_name("type_parameters")
        and fn
        and fn.type == "function_type"
        and _child(fn, "result") == "error"
    ):
        return fn
    return None


def _guarded(branch: Node) -> list[Node]:
    if (
        branch.type != "if_statement"
        or branch.child_by_field_name("initializer")
        or branch.child_by_field_name("alternative")
        or len(body := _body(branch, "consequence")) != 1
        or body[0].type != "return_statement"
        or len(values := _items(body[0])) != 1
    ):
        return []
    return _items(values[0])


def _unwrapped(node: Node | None) -> Node | None:
    while node and node.type == "parenthesized_expression":
        parts = _items(node)
        node = parts[0] if len(parts) == 1 else None
    return node


def _reads_callback(method: Node, field: str) -> bool:
    # A local alias can hide the field from the condition. Check the read
    # itself, excluding same-named method calls and indexed collections.
    for node in _nodes(method, "selector_expression"):
        if _child(node, "field") != field:
            continue
        parent = node.parent
        if parent and (
            (parent.type == "call_expression" and parent.child_by_field_name("function") == node)
            or (
                parent.type in {"index_expression", "slice_expression"}
                and parent.child_by_field_name("operand") == node
            )
        ):
            continue
        return True
    return False


def _nil_guard(node: Node | None, field: str) -> str:
    expr = _unwrapped(node)
    if not expr or expr.type != "binary_expression" or _child(expr, "operator") != "==":
        return ""
    left, right = (_unwrapped(expr.child_by_field_name(side)) for side in ("left", "right"))
    if left and left.type == "nil":
        left, right = right, left
    if (
        not right
        or right.type != "nil"
        or not left
        or left.type != "selector_expression"
        or _child(left, "field") != field
    ):
        return ""
    return _child(left, "operand")


def _forwarded(fn: Node, obj: str, value: Node, setup: list[Node]) -> bool:
    # Require method inputs or a lookup result. A constant could make
    # the reported guard unreachable even on the right receiver.
    if not setup:
        params = _items(fn.child_by_field_name("parameters"))
        return value.type == "identifier" and any(_child(p, "name") == _text(value) for p in params)
    lookup = setup[-1]
    names = _items(lookup.child_by_field_name("left"))
    source = _items(lookup.child_by_field_name("right"))
    if (
        lookup.type != "short_var_declaration"
        or len(names) != 2
        or _text(names[0]) != obj
        or len(source) != 1
        or source[0].type != "call_expression"
        or any(step.type not in {"var_declaration", "assignment_statement"} for step in setup[:-1])
        or any(
            n.type == "composite_literal" or _text(n) in {obj, _text(names[1])}
            for step in setup[:-1]
            for n in _nodes(step, "identifier", "composite_literal")
        )
    ):
        return False
    name = _text(names[1])
    if value.type == "identifier":
        return _text(value) == name
    return value.type == "call_expression" and [
        _text(arg) for arg in _items(value.child_by_field_name("arguments"))
    ] == [name, obj]


def _fallback(fn: Node, owner: str, field: str) -> str:
    steps = _body(fn)
    if len(steps) < 2 or any(
        _text(n) == field for step in steps[:-2] for n in _nodes(step, "field_identifier")
    ):
        return ""
    branch, tail = steps[-2:]
    if (
        not (results := _guarded(branch))
        or not (obj := _nil_guard(branch.child_by_field_name("condition"), field))
        or (call := results[-1]).type != "call_expression"
        or not (name := _child(call, "function")).isidentifier()
        or len(args := _items(call.child_by_field_name("arguments"))) != 2
        or args[0].type != "identifier"
        or _text(args[0]) != obj
        or not _forwarded(fn, obj, args[1], steps[:-2])
        or sum(_text(n) == name for n in _nodes(fn, "identifier")) != 1
    ):
        return ""
    if len(results) == 1:
        callback = f"return {obj}.{field}{_child(call, 'arguments')}"
        if _receiver(fn) == (obj, owner) and _child(fn, "result") == "error":
            return name if _text(tail) in ("return nil", callback) else ""
        return ""
    # A method may return a different instance. It must pass that exact value.
    types = _items(fn.child_by_field_name("result"))
    if (
        len(types) == len(results)
        and _text(types[0]) == "*" + owner
        and _text(types[-1]) == "error"
        and _text(results[0]) == obj
        and all(n.type == "identifier" for n in results[:-1])
        and _text(tail) == "return " + ", ".join([*map(_text, results[:-1]), "nil"])
    ):
        return name
    return ""


def _diagnostic(fn: Node, signature: Node, owner: str, words: set[str], observed: set[str]) -> bool:
    args = _items(fn.child_by_field_name("parameters"))
    expected = _items(signature.child_by_field_name("parameters"))
    steps = _body(fn)
    if (
        len(args) != 2
        or _child(args[0], "type") != "*" + owner
        or any(
            a.type != "parameter_declaration" or len(a.children_by_field_name("name")) > 1
            for a in (*args, *expected)
        )
        or [_child(a, "type") for a in args] != [_child(a, "type") for a in expected]
        or _child(fn, "result") != "error"
        or len(steps) not in (2, 3)
        or _text(steps[-1]) != "return nil"
    ):
        return False
    obj, value = (_child(a, "name") for a in args)
    if not obj or not value or len({obj, value, "_"}) != 3:
        return False
    # Both sides of a supported threshold must be possible for this type.
    kind = _child(args[1], "type")
    bound = ""
    if kind in {"int", "int32", "int64"}:
        bound = rf"(?: && {value} (?:[<>]=?|[!=]=) (?:0|[1-9][0-9]{{0,8}}))?"
    elif kind == "string" or kind.startswith("[]"):
        bound = rf"(?: && len\({value}\) (?:[!=]= 0|> 0|>= 1|< 1|<= 0))?"
    tests: set[str] = set()
    for step in steps[:-1]:
        match = re.fullmatch(
            rf"!?{obj}\.(\w+)(?:\(\))?{bound}",
            _child(step, "condition"),
        )
        if not match or match[1] in tests:
            return False
        tests.add(match[1])
    if (
        not observed.intersection("".join(_parts(test)) for test in tests)
        or (len(steps) == 3 and [_text(v) for v in _guarded(steps[0])] != ["nil"])
        or len(error := _guarded(steps[-2])) != 1
        or (call := error[0]).type != "call_expression"
    ):
        return False
    package = _child(call, "function").partition(".")[0]
    args = _items(call.child_by_field_name("arguments"))
    if not args or args[0].type != "interpreted_string_literal":
        return False
    # The literal must name the topic and a separate reported symptom.
    message = set(_parts(_text(args[0]).partition("%")[0]))
    return bool(
        _child(call, "function") in ("fmt.Errorf", "errors.New")
        and f'"{package}"' in _imports(fn.parent)
        and not _rebound(fn, package)
        and message & words
        and message & (observed - words)
        and message <= observed | words
    )


def _verified_field(struct: _Decl, rule: _Declaration, row: Mapping[str, Any], text: str) -> str:
    owner = struct.row
    fields = [f for f in _nodes(struct.node, "field_declaration") if _child(f, "type") == rule.name]
    if len(fields) != 1:
        return ""
    field = _child(fields[0], "name")
    if _fields(struct).get(field) != rule.name:
        return ""
    start, end = row["start_line"], row["end_line"]
    if not start <= owner.start <= fields[0].end_point.row + 1 <= end or any(
        not s.strip().startswith("//") for s in text.split("\n")[start - 1 : owner.start - 1]
    ):
        return ""
    # A short preview may contain only the opening of an attached Go doc comment.
    shown = row["body"].split("\n")
    if not any(line.startswith(f"{owner.start}\t") for line in shown) and not (
        start < owner.start
        and re.match(rf"{start}\t\s*//[ \t]+{re.escape(owner.name)}\b", shown[0])
    ):
        return ""
    return field


def _matching_call(
    methods: list[Node],
    decls: dict[str, _Decl],
    owner: _Declaration,
    field: str,
    rule: _Declaration,
    intent: tuple[set[str], set[str]],
) -> tuple[_Declaration, _Declaration] | None:
    words, observed = intent
    scope = owner.qualified.rpartition("::")[0]
    root = next((d.node.parent for d in decls.values() if d.row.path == rule.path), None)
    if not root or not (signature := _callback(root, rule)):
        return None
    # Check all qualifying methods before consulting the graph. A missing
    # edge must not break a tie between two checks with the same failure.
    found = []
    checked_names: set[str] = set()
    for method in methods:
        if not _reads_callback(method, field):
            continue
        # An unrecognized guard cannot exclude a competing implementation.
        name = _fallback(method, owner.name, field)
        if not name:
            return None
        caller = decls.get(owner.name + "::" + _child(method, "name"))
        if not caller or caller.node != method:
            return None
        a = caller.row
        if a.path != owner.path or a.qualified != owner.qualified + "::" + a.name:
            return None
        target = decls.get(name)
        if (
            name in checked_names
            or not target
            or target.row.path != rule.path
            or target.row.qualified != scope + "::" + name
        ):
            return None
        checked_names.add(name)
        steps = _body(target.node)
        if len(steps) == 1 and _text(steps[0]) == "return nil":
            continue
        if not _diagnostic(target.node, signature, owner.name, words, observed):
            return None
        found.append((a, target.row))
    if len(found) != 1:
        return None
    return found[0]


def suggest(
    request: Assessment, texts: Mapping[str, str], openings: dict[str, dict[str, Any]]
) -> LinkedPair | None:
    query, sources = request.query, request.sources
    catalog = sources.catalog
    path = next(iter(request.preview))
    row = openings[path]
    if (
        not (intent := _request(query))
        or _claimed(query, catalog)
        or row["kind"] != "other"
        or row["symbol"]
        or any(p != path and not _TEST_PATH.search(p) for p in openings)
    ):
        return None
    words, _ = intent
    owners = [
        d
        for n, ds in catalog._owners.items()
        for d in ds
        if d.path == path and d.kind == "struct" and _parts(n) and set(_parts(n)) <= words
    ]
    if len(owners) != 1 or catalog._owners[owners[0].name] != (owners[0],):
        return None
    owner = owners[0]
    scope = owner.qualified.rpartition("::")[0]

    inputs = words - set(_parts(owner.name)) - set(_parts(_ROLES + " default fallback use apply"))

    def inputs_for(name: str) -> set[str]:
        # Require a known abbreviation on both the field and its callback type.
        parts = set(_parts(name))
        stems = _spelling(name)
        for short, full in (("arg", "argument"), ("opt", "option"), ("param", "parameter")):
            if short in stems:
                parts.add(full)
        return inputs & parts

    types = [
        d
        for name, ds in catalog._owners.items()
        for d in ds
        if d.kind == "type" and d.qualified == scope + "::" + name and inputs_for(name)
    ]
    if len(types) != 1 or types[0].tier != "treesitter":
        return None
    rule = types[0]
    paths = (path, rule.path)
    if (
        not rule.path.endswith(".go")
        or rule.path.rpartition("/")[0] != path.rpartition("/")[0]
        or not any(
            (e.caller.path, e.target.path) == paths and e.kind == "calls" for e in catalog._links
        )
        or not _locations(query, paths)
        or not (checked := verified_pair(paths, sources._passage_docs, texts, openings))
    ):
        return None
    methods: list[Node] = []

    def consider(node: Node) -> None:
        if node.type == "method_declaration" and _receiver_type(node) == owner.name:
            methods.append(node)

    try:
        decls = go_loader(
            catalog,
            checked,
            variants=go_variants(checked),
            builtins=("nil", "len", "error"),
            visit_declaration=consider,
        )()
    except (ValueError, OverflowError):
        return None
    struct = decls.get(owner.name)
    if not struct or struct.row is not owner:
        return None
    field = _verified_field(struct, rule, row, checked[path])
    if not field or not inputs_for(field).intersection(inputs_for(rule.name)):
        return None
    pair = _matching_call(methods, decls, owner, field, rule, intent)
    if not pair:
        return None
    caller_row, target_row = pair
    links = [e for e in catalog._links if e.target is target_row and e.kind == "calls"]
    if len(links) != 1 or links[0].caller is not caller_row:
        return None
    return LinkedPair(*paths, "indexed_call")

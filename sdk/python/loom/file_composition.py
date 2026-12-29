"""Check which wrapper encloses the returned TypeScript function."""

from __future__ import annotations

import re
from collections import Counter
from collections.abc import Callable, Mapping
from typing import TYPE_CHECKING, NamedTuple

from loom.file_callbacks import _steps
from loom.file_options import _child, _items, _nodes, _text
from loom.file_passages import _eligible, actions
from loom.file_selection import _locations, _root

if TYPE_CHECKING:
    from tree_sitter import Node

    from loom.file_catalog import FileCatalog, _Declaration
    from loom.file_links import Link

_ADDED = r"(?:i|we) (?:added|installed|registered|supplied|attached|configured)"
_COLLECTION = re.compile(
    rf"{_ADDED} (?:(?:several|multiple|some|two|three) )?"
    r"(?:(?:a chain|layers|a list|a set) of )?([a-z]+)(?: layers)?"
    r"(?: (?:to|in) (?:the|a|our|my) (?:pipeline|chain|stack))?"
)
_WRAP = re.compile(
    r"where do they (?:wrap|chain|decorate) (?:the )?(?:original )?([a-z]+)"
    r"(?: function| method)?"
)
_ORDER = re.compile(
    r"where (?:is (?:the |their )?(?:(?:nesting|wrapping|composition)(?: order)?|order) "
    r"(?:decided|determined|arranged|set|defined) (?:so(?: that)?|with)|"
    r"does (?:the |their )?(?:composition|nesting|order) (?:put|place|keep)) "
    r"(?:the )?(first|last)(?: ((?!(?:sits|is|ends|on)\b)[a-z]+))? "
    r"(?:(?:sits|is|ends up) )?(?:on the )?"
    r"(outermost|innermost|outside|inside)"
)
_Digest = Callable[[str], bytes]


class Order(NamedTuple):
    collection: bytes
    field: bytes
    first_outside: bool


class Site(NamedTuple):
    link: Link
    order: Order


def requested(catalog: FileCatalog, query: str) -> bool:
    """Terms in comments cannot settle the order when the report asks about both ends."""
    return (
        len(query) <= 256
        and re.match(_ADDED + " ", query, re.I) is not None
        and len(re.findall(r"\bwhere\b", query, re.I)) == 2
        and re.search(r"\b(?:wrap|chain|decorate|nesting|wrapping|composition)\b", query, re.I)
        is not None
        and re.search(r"\b(?:first|last)\b", query, re.I) is not None
        and re.search(r"\b(?:outermost|innermost|outside|inside)\b", query, re.I) is not None
        and all(m.path.endswith(".ts") for m in catalog._modules)
    )


def request(query: str, digest: _Digest) -> Order | None:
    if not (parts := actions(query)):
        return None
    context, left, right = (part.lower() for part in parts)
    if (
        not (collection := _COLLECTION.fullmatch(context))
        or not (field := _WRAP.fullmatch(left))
        or not (order := _ORDER.fullmatch(right))
        or (
            order[2]
            and order[2] not in ("layer", "wrapper", "step")
            and _root(order[2]) != _root(collection[1])
        )
    ):
        return None
    outside = (order[1] == "first") == order[3].startswith("out")
    return Order(digest(_root(collection[1])), digest(field[1]), outside)


def paths(query: str, site: Site | None, digest: _Digest) -> tuple[str, ...]:
    if not site or request(query, digest) != site.order:
        return ()
    return _locations(query, (site.link.caller.path, site.link.target.path))


def calls(catalog: FileCatalog) -> tuple[Link, ...]:
    modules = catalog._modules
    if (
        catalog._links_omitted
        or not 2 <= len(modules) <= 32
        or not 1 <= len(catalog._links) <= 128
        or not all(m.path.endswith(".ts") for m in modules)
        or sum(m.size_bytes or 0 for m in modules) > 128 * 1024
    ):
        return ()
    owners = Counter((d.path, d.name) for rows in catalog._owners.values() for d in rows)
    return tuple(
        edge
        for edge in catalog._links
        if edge.kind == "calls"
        and edge.caller.name != edge.target.name
        and edge.caller.path.rpartition("/")[0] == edge.target.path.rpartition("/")[0]
        and all(
            row.kind == "function"
            and row.tier == "treesitter"
            and row not in catalog._contracts
            and _eligible(row.path)
            and owners[row.path, row.name] == 1
            and row.qualified == row.path[:-3].replace("/", ".") + "::" + row.name
            for row in (edge.caller, edge.target)
        )
    )


def _only(node: Node | None, kind: str) -> Node | None:
    parts = _items(node)
    return parts[0] if len(parts) == 1 and parts[0].type == kind else None


def _identifier(node: Node | None) -> str:
    if node and node.type == "identifier" and (name := _text(node)).isidentifier():
        return name
    return ""


def _implementation(root: Node, row: _Declaration, imported: _Declaration | None) -> Node | None:
    """Accept one default implementation with optional signatures and type declarations."""
    found = None
    for item in _items(root):
        if item.type in ("interface_declaration", "type_alias_declaration"):
            continue
        if item.type == "import_statement":
            if item.children[1].type == "type":
                continue
            if not imported:
                return None
            path = "./" + imported.path.rsplit("/", 1)[-1][:-3]
            if (
                _child(item, "source") not in (f"'{path}'", f'"{path}"')
                or _identifier(_only(item.children[1], "identifier")) != imported.name
            ):
                return None
            imported = None
            continue
        if (
            item.type != "export_statement"
            or item.children[1].type != "default"
            or not (fn := item.child_by_field_name("declaration"))
            or _child(fn, "name") != row.name
            or found
        ):
            return None
        if fn.type == "function_signature":
            continue
        if (
            fn.type != "function_declaration"
            or fn.children[0].type != "function"
            or fn.start_point.row + 1 != row.start
            or fn.end_point.row + 1 != row.end
        ):
            return None
        found = fn
    return found if imported is None else None


def _parameters(fn: Node, *, rest: bool = False) -> tuple[str, ...]:
    if fn.children[0].type == "async":
        return ()
    if single := _identifier(fn.child_by_field_name("parameter")):
        return () if rest else (single,)
    names = []
    for p in _items(fn.child_by_field_name("parameters")):
        if p.type != "required_parameter" or p.child_by_field_name("value"):
            return ()
        pattern = p.child_by_field_name("pattern")
        if rest:
            if not pattern or pattern.type != "rest_pattern":
                return ()
            pattern = _only(pattern, "identifier")
        if not (name := _identifier(pattern)):
            return ()
        names.append(name)
    return tuple(names)


def _rest(fn: Node) -> str:
    names = _parameters(fn, rest=True)
    return names[0] if len(names) == 1 else ""


def _arguments(call: Node) -> Node | None:
    args = call.child_by_field_name("arguments")
    if (
        call.type != "call_expression"
        or any(ch.type == "?." for ch in call.children)
        or not args
        or args.type != "arguments"
    ):
        return None
    return args


def _argument(call: Node, kind: str) -> Node | None:
    return _only(_arguments(call), kind)


def _member(node: Node | None, owner: str) -> str:
    if (
        not node
        or node.type != "member_expression"
        or node.child_by_field_name("optional_chain")
        or _identifier(node.child_by_field_name("object")) != owner
    ):
        return ""
    return _child(node, "property")


def _spread(call: Node) -> str:
    return _identifier(_only(_argument(call, "spread_element"), "identifier"))


def _order(fn: Node) -> bool | None:
    """The reducer can nest either operand outside the other, in either iteration order."""
    items = _rest(fn)
    body = _steps(fn)
    if not items or not 1 <= len(body) <= 3 or body[-1].type != "return_statement":
        return None
    for early in body[:-1]:
        # These guards cannot intercept a chain of two or more functions.
        if (
            early.type != "if_statement"
            or early.child_by_field_name("alternative")
            or not re.fullmatch(
                rf"\(\s*{items}\s*\.\s*length\s*===\s*[01]\s*\)", _child(early, "condition")
            )
            or not _only(early.child_by_field_name("consequence"), "return_statement")
        ):
            return None
    fold = _only(body[-1], "call_expression")
    if (
        not fold
        or (op := _member(fold.child_by_field_name("function"), items))
        not in ("reduce", "reduceRight")
        or not (step := _argument(fold, "arrow_function"))
        or len(params := _parameters(step)) != 2
        or not (wrapper := step.child_by_field_name("body"))
        or wrapper.type != "arrow_function"
        or not (args := _rest(wrapper))
        or len({*params, args}) != 3
        or not (outer := wrapper.child_by_field_name("body"))
        or not (inner := _argument(outer, "call_expression"))
        or _spread(inner) != args
    ):
        return None
    functions = _child(outer, "function"), _child(inner, "function")
    if functions not in (params, params[::-1]):
        return None
    return (functions == params) == (op == "reduce")


def _mapping(chain: Node, collection: str) -> str:
    call = chain.child_by_field_name("value")
    if (
        not call
        or _member(call.child_by_field_name("function"), collection) != "map"
        or not (each := _argument(call, "arrow_function"))
        or len(params := _parameters(each)) != 1
        or not (body := each.child_by_field_name("body"))
        or _child(body, "function") != params[0]
        or not (arg := _identifier(_argument(body, "identifier")))
        or arg == params[0]
    ):
        return ""
    return arg


def _application(step: Node, target: str, chain: str) -> tuple[str, str] | None:
    if (
        step.type != "expression_statement"
        or not (assign := _only(step, "assignment_expression"))
        or not (field := _identifier(assign.child_by_field_name("left")))
        or not (outer := assign.child_by_field_name("right"))
        or not (slot := _argument(outer, "member_expression"))
        or not (source := _identifier(slot.child_by_field_name("object")))
        or _member(slot, source) != field
        or not (inner := outer.child_by_field_name("function"))
        or _child(inner, "function") != target
        or _spread(inner) != chain
    ):
        return None
    return source, field


def _closure(value: Node, protected: set[str]) -> bool:
    """A wrapper can invoke a callback while map is still visiting the array."""
    if value.type != "arrow_function":
        return False
    for node in _nodes(
        value,
        "identifier",
        "shorthand_property_identifier",
        "this",
        "assignment_expression",
        "augmented_assignment_expression",
        "update_expression",
    ):
        if node.type != "identifier" or _text(node) in protected or "\\" in _text(node):
            return False
    return True


def _setup(
    before: list[Node], inputs: set[str], source: str, field: str, context: str, collection: str
) -> bool:
    """Only local construction, a placeholder and read-only context may precede the map."""
    protected = {source, context, collection, "eval", "arguments", "globalThis", "Function"}
    bound = inputs.copy()
    for step in before:
        if step.type != "lexical_declaration" or not (d := _only(step, "variable_declarator")):
            return False
        name = _identifier(d.child_by_field_name("name"))
        value = d.child_by_field_name("value")
        if not name or name in bound:
            return False
        if name == field:
            if step.children[0].type != "let" or (value and not _closure(value, protected)):
                return False
        elif name == source:
            if (
                step.children[0].type != "const"
                or not value
                or not (args := _arguments(value))
                or _identifier(value.child_by_field_name("function")) not in inputs
                or any(_identifier(arg) not in inputs for arg in _items(args))
            ):
                return False
        elif name == context:
            if step.children[0].type != "const" or not value or value.type != "object":
                return False
            for pair in _items(value):
                item = pair.child_by_field_name("value")
                if pair.type != "pair" or not _child(pair, "key").isidentifier() or not item:
                    return False
                if not _closure(item, protected) and not (
                    source in bound and _member(item, source)
                ):
                    return False
        else:
            return False
        bound.add(name)
    return {source, field, context} <= bound


def _wrapped(fn: Node, target: str) -> tuple[str, str] | None:
    collection = _rest(fn)
    steps = _steps(fn)
    if not collection or len(steps) != 1 or steps[0].type != "return_statement":
        return None
    layer = _only(steps[0], "arrow_function")
    inputs: set[str] = set()
    while layer and layer.type == "arrow_function":
        names = _parameters(layer)
        if not names or len(set(names)) != len(names) or inputs.intersection(names):
            return None
        inputs.update(names)
        layer = layer.child_by_field_name("body")
    if not layer or layer.type != "statement_block":
        return None
    steps = _items(layer)
    if len(steps) < 4:
        return None
    declaration, assignment, returned = steps[-3:]
    if (
        declaration.type != "lexical_declaration"
        or declaration.children[0].type != "const"
        or not (chain := _only(declaration, "variable_declarator"))
        or not (name := _identifier(chain.child_by_field_name("name")))
        or not (context := _mapping(chain, collection))
        or not (application := _application(assignment, target, name))
    ):
        return None
    source, field = application
    if (
        len({collection, target, name, field, source, context}) != 6
        or inputs.intersection({collection, target, name, field})
        or not _setup(steps[:-3], inputs, source, field, context, collection)
        or returned.type != "return_statement"
        or not (obj := _only(returned, "object"))
        or len(parts := _items(obj)) != 2
        or parts[0].type != "spread_element"
        or _identifier(_only(parts[0], "identifier")) != source
        or parts[1].type != "shorthand_property_identifier"
        or _text(parts[1]) != field
    ):
        return None
    return collection, field


def site(candidates: tuple[Link, ...], roots: Mapping[str, Node], digest: _Digest) -> Site | None:
    found = None
    for edge in candidates:
        caller, target = edge.caller, edge.target
        if caller.path not in roots or target.path not in roots:
            return None
        fn = _implementation(roots[caller.path], caller, target)
        helper = _implementation(roots[target.path], target, None)
        if not fn or not helper or (outside := _order(helper)) is None:
            continue
        if roles := _wrapped(fn, target.name):
            if found:
                return None
            collection, field = roles
            found = Site(edge, Order(digest(_root(collection)), digest(field.lower()), outside))
    return found

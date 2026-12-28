"""Locate a TypeScript function that keeps callable properties of an object."""

from __future__ import annotations

import re
from collections import Counter
from collections.abc import Callable, Iterator
from hashlib import sha256
from itertools import pairwise
from typing import TYPE_CHECKING

from loom.file_callbacks import _binding, _compact, _shadowed, _steps
from loom.file_intent import sentences
from loom.file_options import _child, _items, _text
from loom.file_overloads import _guard
from loom.file_selection import _OTHER_INTENT

if TYPE_CHECKING:
    from typing import Literal

    from tree_sitter import Node

    from loom.file_catalog import FileCatalog

    _Write = Literal["binding", "property"] | None

_FUNCTIONS = frozenset({"function_declaration", "generator_function_declaration"})
_VALUE = r"(?:a (?:number|string|boolean|(?:plain|configuration|settings|data) object)|an object)"
_OBJECT = r"(?:the|an) object (?:I|we) (?:passed to|supplied to|gave)"
_NAME = r"([a-z][a-zA-Z]+)"
_GROUP = r"((?:[a-z]+ )?[a-z]+s)"
_ENTRY = re.compile(rf"(?:One|An|The) (?:entry|value) in {_OBJECT} {_NAME} is {_VALUE}")
_INCLUDED = re.compile(
    rf"(?:I|We) (?:included|put) {_VALUE} (?:alongside|among) the {_GROUP} in {_OBJECT} {_NAME}"
)
_EXCLUDED = re.compile(
    rf"(?:I|We) (?:included|put) {_VALUE} in (?:the|an) object (?:I|we) (?:gave|passed|supplied),? "
    r"(?:and|but) it was (?:left out|dropped|skipped|excluded)"
)
_WHERE = r"(?:[Ww]here|[Aa]t what point)"
_REMOVE = re.compile(
    rf"{_WHERE} (?:is (?:it|that entry) (?:filtered out of|excluded from|removed from)|"
    r"does it (?:drop|skip|exclude) (?:it|that (?:entry|value)) from) "
    rf"(?:the |its )?(?:set of )?{_GROUP}(?: it uses)?"
)
_KEEP = re.compile(
    rf"{_WHERE} does {_NAME} (?:decide|choose) which (?:entries|values) to keep as {_GROUP}"
)
_DIRECT = re.compile(
    rf"{_WHERE} does {_NAME} (?:drop|skip|exclude|filter out) "
    rf"non-?function (?:entries|values) from (?:the |its )?{_GROUP}"
)


def _key(name: str, collection: str) -> bytes:
    return sha256(f"{name}\0{collection}".encode()).digest()


def filter_request(catalog: FileCatalog, query: str) -> tuple[str, bytes] | None:
    if (
        len(query) > 256
        or not query.isascii()
        or not re.search(r"\b(?:entry|entries|values?|included|put)\b", query)
        or re.search(r"\b(?:not|no|never|only|other|without|or|different|except)\b", query, re.I)
        or _OTHER_INTENT.search(query)
    ):
        return None
    parts = sentences(query)
    if len(parts) == 1 and (direct := _DIRECT.fullmatch(parts[0].action)):
        name, collection = direct.groups()
    elif len(parts) == 2 and (keep := _KEEP.fullmatch(parts[0].action)):
        if parts[1].asked or not _EXCLUDED.fullmatch(parts[1].text):
            return None
        name, collection = keep.groups()
    elif len(parts) == 2 and not parts[0].asked and (drop := _REMOVE.fullmatch(parts[1].action)):
        collection = drop[1]
        if entry := _ENTRY.fullmatch(parts[0].text):
            name = entry[1]
        elif (included := _INCLUDED.fullmatch(parts[0].text)) and collection in (
            included[1],
            included[1].split()[-1],
        ):
            name = included[2]
        else:
            return None
    else:
        return None
    collection = collection.split()[-1]
    owners = catalog._owners.get(name, ())
    if len(owners) != 1 or not name.endswith(collection.capitalize()):
        return None
    row = owners[0]
    if (
        row.kind != "function"
        or row.tier != "treesitter"
        or not row.path.endswith(".ts")
        or row.qualified != row.path[:-3].replace("/", ".") + "::" + name
    ):
        return None
    return row.path, _key(name, collection)


def _warning(step: Node, access: str, block: Node) -> bool:
    """A local helper could capture the destination and copy an undefined entry."""
    if (
        step.type != "if_statement"
        or step.child_by_field_name("alternative")
        or not re.fullmatch(
            r"""\(\w+(?:\.\w+)*\s*(?:!==|===)\s*('[a-z]+'|"[a-z]+")\)""", _child(step, "condition")
        )
        or len(nested := _steps(step, "consequence")) != 1
        or _guard(nested[0]) != f"(typeof {access}==='undefined')"
    ):
        return False
    messages = _steps(nested[0], "consequence")
    if (
        len(messages) != 1
        or messages[0].type != "expression_statement"
        or messages[0].named_child_count != 1
    ):
        return False
    call = messages[0].named_children[0]
    args = _items(call.child_by_field_name("arguments"))
    if (
        call.type != "call_expression"
        or not (callee := _child(call, "function")).isidentifier()
        or len(callee) > 128
        or _shadowed(block, {callee})
        or len(args) != 1
    ):
        return False
    arg = args[0]
    key = access.partition("[")[2].removesuffix("]")
    if _text(arg) == key or arg.type == "string":
        return True
    return arg.type == "template_string" and all(
        child.type in ("string_fragment", "escape_sequence")
        or (child.type == "template_substitution" and _text(child) == "$" + "{" + key + "}")
        for child in _items(arg)
    )


def _uses(roots: list[Node]) -> Iterator[tuple[Node, _Write]]:
    """Track rebinding separately from modifying a property on the same object."""
    pending: list[tuple[Node, _Write]] = [(root, None) for root in roots]
    while pending:
        node, writing = pending.pop()
        yield node, writing
        target = None
        if node.type in (
            "assignment_expression",
            "augmented_assignment_expression",
            "for_in_statement",
        ):
            target = node.child_by_field_name("left")
            writing = "binding"
        elif node.type == "variable_declarator" and node.child_by_field_name("value"):
            # A script's var initializer can overwrite a hoisted function.
            target = node.child_by_field_name("name")
            writing = "binding"
        elif node.type == "update_expression" or (
            node.type == "unary_expression" and _child(node, "operator") == "delete"
        ):
            target = node.child_by_field_name("argument")
            writing = "binding"
        elif writing and node.type in (
            "assignment_pattern",
            "object_assignment_pattern",
            "pair_pattern",
        ):
            target = node.child_by_field_name("value" if node.type == "pair_pattern" else "left")
        elif writing and node.type in ("member_expression", "subscript_expression"):
            # Computing an index reads it. Only the object receives the write.
            target = node.child_by_field_name("object")
            writing = "property"
        elif node.type in ("call_expression", "new_expression"):
            # Updating the returned object only reads the call arguments.
            writing = None
        pending.extend(
            (child, writing if target is None or child == target else None)
            for child in node.named_children
        )


def filter_owners(root: Node) -> frozenset[str]:
    # A signature can describe a function but only one declaration can implement it.
    owners: Counter[str] = Counter()
    module = False
    for item in _items(root):
        if item.type in ("import_statement", "export_statement"):
            module = True
        if item.type == "export_statement":
            item = item.child_by_field_name("declaration") or item
        if item.type in _FUNCTIONS:
            owners[_child(item, "name")] += 1
    for node, writing in _uses([root]):
        if not module:
            # Scripts can expose globals via this and promote a block
            # function to the surrounding scope under legacy semantics.
            if node.type == "this":
                return frozenset()
            if node.type in _FUNCTIONS and node.parent != root:
                owners.pop(_child(node, "name"), None)
        if node.type in (
            "identifier",
            "shorthand_property_identifier_pattern",
            "property_identifier",
            "shorthand_property_identifier",
        ):
            name = _text(node)
            if (
                name in ("eval", "Function", "globalThis", "global", "window", "self")
                or "\\" in name
            ):
                return frozenset()
            if name == "Object":
                # An alias can replace Object.keys without writing through
                # the original name. Require a direct member read.
                parent = node.parent
                if (
                    writing
                    or not parent
                    or parent.type != "member_expression"
                    or parent.child_by_field_name("object") != node
                    or _child(parent, "property") != "keys"
                ):
                    return frozenset()
            if writing == "binding" and node.type != "property_identifier":
                owners.pop(name, None)
    if _shadowed(root, {"Object"}):
        return frozenset()
    return frozenset(name for name, count in owners.items() if count == 1)


def _indexed(node: Node | None, collection: str, index: str) -> bool:
    return bool(
        node
        and node.type == "subscript_expression"
        and not node.child_by_field_name("optional_chain")
        and _child(node, "object") == collection
        and _child(node, "index") == index
    )


def _copy(guard: Node, source: str, result: str, key: str) -> bool:
    steps = _steps(guard, "consequence")
    if len(steps) != 1 or steps[0].type != "expression_statement":
        return False
    exprs = _items(steps[0])
    return (
        len(exprs) == 1
        and exprs[0].type == "assignment_expression"
        and _indexed(exprs[0].child_by_field_name("left"), result, key)
        and _indexed(exprs[0].child_by_field_name("right"), source, key)
    )


def _keys_call(call: Node | None, obj: str) -> bool:
    return bool(
        call
        and call.type == "call_expression"
        and _compact(call) == f"Object.keys({obj})"
        and [_text(n) for n in _items(call.child_by_field_name("arguments"))] == [obj]
    )


def _enumerates(step: Node, obj: str) -> bool:
    name, _ = _binding(step)
    return (
        name.isidentifier()
        and len(name) <= 128
        and _keys_call(step.named_children[0].child_by_field_name("value"), obj)
    )


def _iteration(loop: Node, keys: str) -> tuple[str, str] | None:
    """The first binding reads one key on every iteration."""
    start = loop.child_by_field_name("initializer")
    body = _steps(loop)
    if not start or not body:
        return None
    i, zero = _binding(start)
    key, _ = _binding(body[0])
    if (
        not all(x.isidentifier() and len(x) <= 128 for x in (i, keys, key))
        or len({i, keys, key}) != 3
        or zero != "0"
        or _child(start, "kind") != "let"
        or not re.fullmatch(rf"{i}\s*<\s*{keys}\s*\.\s*length", _child(loop, "condition"))
        or _compact(loop.child_by_field_name("increment")) != f"{i}++"
        or not _indexed(body[0].named_children[0].child_by_field_name("value"), keys, i)
    ):
        return None
    return i, key


def _caught(steps: list[Node]) -> dict[str, Node]:
    """An uninitialized binding can hold an error from a catch block."""
    captured = {}
    for declaration, check in pairwise(steps):
        name, value = _binding(declaration)
        if (
            not name.isidentifier()
            or len(name) > 128
            or name == "undefined"
            or value
            or check.type != "try_statement"
        ):
            continue
        catch = check.child_by_field_name("handler")
        if not catch or not (arg := _child(catch, "parameter")).isidentifier():
            continue
        statements = _steps(catch)
        if len(statements) != 1 or statements[0].type != "expression_statement":
            continue
        assignments = _items(statements[0])
        if (
            len(assignments) == 1
            and assignments[0].type == "assignment_expression"
            and (lhs := assignments[0].child_by_field_name("left"))
            and _text(lhs) == name
            and _child(assignments[0], "right") == arg
        ):
            captured[name] = lhs
    return captured


def _falls_through(steps: list[Node], captured: set[str]) -> bool:
    # Do not cross an early exit to reach an unused loop.
    for step in steps:
        if step.type not in ("lexical_declaration", "if_statement", "try_statement"):
            return False
        for node, _ in _uses([step]):
            if node.type == "return_statement":
                return False
            if node.type == "throw_statement":
                args = _items(node)
                if not (
                    len(args) == 1
                    and (name := _text(args[0])) in captured
                    and _guard(step) == f"({name})"
                    and _steps(step, "consequence") == [node]
                ):
                    return False
    return True


def _handoff(tail: list[Node], result: str, source: str, keys: str) -> bool:
    """Require the result, its keys, or a returned function iterating those keys."""
    if tail[0].type == "return_statement":
        args = _items(tail[0])
        return len(args) == 1 and (_text(args[0]) == result or _keys_call(args[0], result))
    if len(tail) < 2 or not _enumerates(tail[0], result) or tail[-1].type != "return_statement":
        return False
    filtered, _ = _binding(tail[0])
    returned = _items(tail[-1])
    if len(returned) != 1 or filtered in {result, source, keys, "Object", "undefined"}:
        return False
    if len(tail) == 2 and _text(returned[0]) == filtered:
        return True
    captured = _caught(tail[1:-1])
    outer = {result, filtered, *captured}
    if (
        len(captured) > 1
        or returned[0].type != "function_expression"
        or "arguments" in outer
        or _shadowed(returned[0], outer)
        or not _falls_through(tail[1:-1], set())
    ):
        return False
    # Ignore type queries. A later read of the original entries or a
    # second write into the filtered object invalidates the evidence.
    key_reads = 0
    for node, writing in _uses(tail[1:]):
        if node.type in (
            "identifier",
            "shorthand_property_identifier",
            "shorthand_property_identifier_pattern",
        ):
            token = _text(node)
            if token in (keys, source) and (not node.parent or node.parent.type != "type_query"):
                return False
            if writing and token in captured and captured[token] != node:
                return False
            if writing and token in (filtered, result):
                return False
            if token == result:
                parent = node.parent
                if not parent or not (
                    (
                        parent.type == "subscript_expression"
                        and parent.child_by_field_name("object") == node
                    )
                    or (
                        parent.type == "arguments"
                        and parent.parent
                        and parent.parent.type == "call_expression"
                        and _child(parent.parent, "function").isidentifier()
                    )
                ):
                    return False
            if token == filtered:
                parent = node.parent
                if not parent or parent.child_by_field_name("object") != node:
                    return False
                if parent.type == "subscript_expression":
                    key_reads += 1
                elif not (
                    parent.type == "member_expression" and _child(parent, "property") == "length"
                ):
                    return False
    # The loop below must contain the only indexed use of the key array.
    if key_reads != 1:
        return False
    consumer = _steps(returned[0])
    for i, loop in enumerate(consumer):
        if loop.type != "for_statement" or not (pair := _iteration(loop, filtered)):
            continue
        if not _falls_through(consumer[:i], set(captured)):
            return False
        # A declaration later in the body can hide the loop counter before
        # the very first subscript, including a block-scoped function.
        scope = loop.child_by_field_name("body")
        if not scope or _shadowed(scope, {pair[0]}):
            return False
        body = _steps(loop)
        if (
            len(body) > 1
            and _binding(body[1])[0]
            and _indexed(body[1].named_children[0].child_by_field_name("value"), result, pair[1])
        ):
            return True
    return False


def filter_key(fn: Node, name: str, owners: Callable[[Node], frozenset[str]]) -> bytes | None:
    """Prove that a loop over input keys copies the same guarded entry into a fresh object."""
    if fn.type != "function_declaration" or fn.descendant_count > 16384:
        return None
    params = _items(fn.child_by_field_name("parameters"))
    if (
        len(params) != 1
        or params[0].type != "required_parameter"
        or params[0].child_by_field_name("value")
    ):
        return None
    source = _child(params[0], "pattern")
    if not source.islower() or not source.endswith("s") or not name.endswith(source.capitalize()):
        return None
    steps = _steps(fn)
    if len(steps) < 4 or steps[2].type != "for_statement":
        return None
    keys, _ = _binding(steps[0])
    result, initial = _binding(steps[1])
    if not _enumerates(steps[0], source) or initial != "{}":
        return None
    body = _steps(steps[2])
    if len(body) not in (2, 3) or not (pair := _iteration(steps[2], keys)):
        return None
    i, key = pair
    names = {name, source, keys, result, i, key, "Object"}
    if (
        "undefined" in names
        or len(names) != 7
        or any(not x.isidentifier() or len(x) > 128 for x in names)
    ):
        return None
    entry = f"{source}[{key}]"
    block = fn.child_by_field_name("body")
    if not block or (len(body) == 3 and not _warning(body[1], entry, block)):
        return None
    guard = body[-1]
    if _guard(guard) != f"(typeof {entry}==='function')" or not _copy(guard, source, result, key):
        return None
    if not _handoff(steps[3:], result, source, keys):
        return None
    parent = fn.parent
    if parent and parent.type == "export_statement":
        parent = parent.parent
    if (
        not parent
        or parent.type != "program"
        or parent.has_error
        or parent.descendant_count > 65536
        or name not in owners(parent)
        or _shadowed(block, {"Object"})
        or any(s.type in _FUNCTIONS and _child(s, "name") in names for s in steps)
    ):
        return None
    return _key(name, source)

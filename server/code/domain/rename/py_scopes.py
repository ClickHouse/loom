"""Python's rules for a rename plan's facts: the role each identifier token plays, the
scope a lookup from it starts in, and how a name resolves (LEGB, class bodies read by
position and skipped by the scopes nested in them). Pure: tree-sitter nodes arrive as
arguments, and `facts.file_facts` drives these functions over one file.

Every node type and field name the rules read is in `NODE_TYPES` and `FIELDS`, which
`tests/unit/test_code_rename_grammar_probe.py` checks against the loaded grammar: a
grammar upgrade that renames a node fails that test instead of dropping sites.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Sequence
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from server.code.domain.rename.facts import Role, Scope, ScopeKind, VarKind

IDENT_TYPES = frozenset({"identifier"})
SCOPE_KINDS: dict[str, ScopeKind] = {
    "module": "module",
    "class_definition": "class",
    "function_definition": "function",
    "lambda": "function",
    "list_comprehension": "comprehension",
    "set_comprehension": "comprehension",
    "dictionary_comprehension": "comprehension",
    "generator_expression": "comprehension",
}
# Containers an assignment, `for`, `with`, `except` or `del` target can nest a name in.
_PATTERNS = frozenset(
    "pattern_list tuple_pattern list_pattern list_splat_pattern tuple list"
    " parenthesized_expression expression_list".split()
)
_PARAMETER_LISTS = frozenset({"parameters", "lambda_parameters", "typed_parameter"})
_DEFAULTED = frozenset({"default_parameter", "typed_default_parameter"})
_ANNOTATED = _DEFAULTED | {"typed_parameter"}
_IMPORTS = frozenset({"import_statement", "import_from_statement", "aliased_import"})
_CASE = frozenset({"case_pattern", "keyword_pattern", "class_pattern"})
# Module-level statements whose blocks still run at module scope.
_COMPOUND = frozenset(
    "block if_statement elif_clause else_clause try_statement except_clause"
    " finally_clause with_statement".split()
)
# What a literal on the right of `x = ...` makes `x`, for typing its members.
_LITERAL_TYPES = {
    "list": "list",
    "list_comprehension": "list",
    "dictionary": "dict",
    "dictionary_comprehension": "dict",
    "set": "set",
    "set_comprehension": "set",
    "tuple": "tuple",
    "string": "str",
    "concatenated_string": "str",
    "integer": "int",
    "float": "float",
    "true": "bool",
    "false": "bool",
}
_STRING_PARTS = frozenset({"string_content", "escape_sequence", "interpolation", "string"})
_OTHER_TYPES = frozenset(
    "call argument_list keyword_argument attribute subscript dotted_name relative_import"
    " wildcard_import decorated_definition decorator named_expression assignment"
    " augmented_assignment for_statement for_in_clause as_pattern as_pattern_target"
    " delete_statement global_statement nonlocal_statement type generic_type"
    " type_parameter type_alias_statement binary_operator none splat_pattern"
    " dictionary_splat_pattern string_start string_end comment with_item list_splat"
    " dictionary_splat".split()
)
NODE_TYPES = IDENT_TYPES.union(
    SCOPE_KINDS,
    _PATTERNS,
    _PARAMETER_LISTS,
    _DEFAULTED,
    _IMPORTS,
    _CASE,
    _COMPOUND,
    _LITERAL_TYPES,
    _STRING_PARTS,
    _OTHER_TYPES,
)
FIELDS = frozenset(
    "name alias body parameters type_parameters return_type superclasses value type left"
    " right function object attribute module_name arguments subscript".split()
)
_DYNAMIC_IMPORTS = frozenset({"importlib.import_module", "import_module", "__import__"})
# Calls whose string argument is a type: annotations by another spelling.
_FORWARD_REFS = frozenset({"cast", "TypeVar"})
_STAR = re.compile(rb"\bimport\s*\*")


def _text(node: Any, source: bytes) -> str:
    return source[node.start_byte : node.end_byte].decode("utf-8", "replace")


def _is(parent: Any, field: str, node: Any) -> bool:
    return bool(parent.child_by_field_name(field) == node)


# ---------------------------------------------------------------------------- scopes


def enclosing(node: Any) -> Any:
    """The scope node a lookup from `node` starts in; None at the module. A function's
    defaults, annotations and decorators, a class's bases and a comprehension's first
    iterable run outside the scope node that holds them."""
    child, outside, first_iter = node, False, None
    while (parent := child.parent) is not None:
        t = parent.type
        if (t in _DEFAULTED and _is(parent, "value", child)) or (
            t in _ANNOTATED and _is(parent, "type", child)
        ):
            outside = True
        elif t == "for_in_clause" and _is(parent, "right", child):
            first_iter = parent
        elif t in SCOPE_KINDS:
            if _evaluates_in(parent, child, outside=outside, first_iter=first_iter):
                return None if t == "module" else parent
            outside, first_iter = False, None
        child = parent
    return None


def _evaluates_in(scope: Any, child: Any, *, outside: bool, first_iter: Any) -> bool:
    t = scope.type
    if t == "module":
        return True
    if t in ("function_definition", "lambda"):
        if _is(scope, "parameters", child):
            return not outside
        return _is(scope, "body", child) or _is(scope, "type_parameters", child)
    if t == "class_definition":
        return _is(scope, "body", child) or _is(scope, "type_parameters", child)
    clauses = [c for c in scope.named_children if c.type == "for_in_clause"]
    return not (first_iter is not None and child == first_iter == clauses[0])


def scope_info(node: Any, source: bytes) -> tuple[Any, str, bool, bool, tuple[str, ...]]:
    """(owner name node, receiver, arrow, dynamic, bases) of a scope node."""
    if node.type == "class_definition":
        supers = node.child_by_field_name("superclasses")
        bases = tuple(
            _text(b, source)
            for b in (supers.named_children if supers is not None else ())
            if b.type not in ("keyword_argument", "dictionary_splat", "list_splat", "comment")
        )
        return node.child_by_field_name("name"), "", False, False, bases
    if node.type == "function_definition":
        return node.child_by_field_name("name"), _method_receiver(node, source), False, False, ()
    return None, "", False, False, ()


def _decorators(fn: Any) -> list[Any]:
    holder = fn.parent
    return [] if holder.type != "decorated_definition" else holder.named_children[:-1]


def _method_receiver(fn: Any, source: bytes) -> str:
    """The first parameter of a method that is not static (`self`, `cls`), else ''."""
    holder = fn.parent.parent if fn.parent.type == "decorated_definition" else fn.parent
    if holder.type != "block" or holder.parent.type != "class_definition":
        return ""
    if any(_text(d, source).lstrip("@").strip().endswith("staticmethod") for d in _decorators(fn)):
        return ""
    params = fn.child_by_field_name("parameters").named_children
    first = params[0] if params else None
    if first is not None and first.type in ("typed_parameter", *_DEFAULTED):
        first = first.child_by_field_name("name") or first.named_children[0]
    return _text(first, source) if first is not None and first.type == "identifier" else ""


# ---------------------------------------------------------------------------- roles


# (role, variable kind) of a token by its parent, or None to read it as a target or a ref.
_Rule = Callable[[Any, Any], "tuple[Role, VarKind | None] | None"]


def _decl(kind: VarKind) -> tuple[Role, VarKind | None]:
    return "decl", kind


def _name_decl(kind: VarKind) -> _Rule:
    return lambda parent, node: _decl(kind) if _is(parent, "name", node) else None


def _splat(parent: Any, node: Any) -> tuple[Role, VarKind | None] | None:
    return _decl("param") if parent.parent.type in _PARAMETER_LISTS else None


def _field_role(field: str, role: Role) -> _Rule:
    return lambda parent, node: (role, None) if _is(parent, field, node) else None


def _case_alias(parent: Any, node: Any) -> tuple[Role, VarKind | None] | None:
    in_case = parent.parent.type == "case_pattern" and parent.named_children[-1] == node
    return _decl("case") if in_case else None


def _declares_types(type_parameter: Any) -> bool:
    holder = type_parameter.parent
    if holder.type in ("function_definition", "class_definition"):
        return True
    return holder.type == "generic_type" and _alias_left(holder.parent)


def _alias_left(node: Any) -> bool:
    return node.type == "type" and _is(node.parent, "left", node)


def _type_role(parent: Any, node: Any) -> tuple[Role, VarKind | None] | None:
    """`type T = ...` and the type parameters of a def, class or alias declare."""
    holder = parent.parent
    if holder.type == "type_alias_statement" and _is(holder, "left", parent):
        return _decl("type")
    if holder.type == "type_parameter" and _declares_types(holder):
        return _decl("type")
    return None


def _generic_role(parent: Any, node: Any) -> tuple[Role, VarKind | None] | None:
    first = parent.named_children[0] == node
    return _decl("type") if first and _alias_left(parent.parent) else None


def _dotted_role(dotted: Any, node: Any) -> tuple[Role, VarKind | None]:
    holder, first = dotted.parent, dotted.named_children[0] == node
    t = holder.type
    if t == "import_statement":
        return _decl("import") if first else ("import_spec", None)
    if t == "import_from_statement" and not _is(holder, "module_name", dotted):
        return _decl("from_import")
    if t in _IMPORTS or t == "relative_import":
        return "import_spec", None
    if t in ("case_pattern", "keyword_pattern") and dotted.named_child_count == 1:
        return _decl("case")  # a bare name in a pattern captures
    return ("ref", None) if first else ("member", None)


_ROLE_RULES: dict[str, _Rule] = {
    "function_definition": _name_decl("def"),
    "class_definition": _name_decl("class"),
    "parameters": lambda parent, node: _decl("param"),
    "lambda_parameters": lambda parent, node: _decl("param"),
    "typed_parameter": lambda parent, node: _decl("param"),
    "default_parameter": _name_decl("param"),
    "typed_default_parameter": _name_decl("param"),
    "list_splat_pattern": _splat,
    "dictionary_splat_pattern": _splat,
    "named_expression": _name_decl("walrus"),
    "dotted_name": _dotted_role,
    "aliased_import": lambda parent, node: _decl("import_alias"),
    "global_statement": lambda parent, node: ("ref", None),
    "nonlocal_statement": lambda parent, node: ("ref", None),
    "attribute": _field_role("attribute", "member"),
    "keyword_argument": _field_role("name", "kwarg"),
    "keyword_pattern": lambda parent, node: ("kwarg", None),
    "splat_pattern": lambda parent, node: _decl("case"),
    "as_pattern": _case_alias,
    "type": _type_role,
    "generic_type": _generic_role,
}


def role(node: Any) -> tuple[Role, VarKind | None]:
    """(role, variable kind) of an identifier token; the kind is None unless it binds."""
    parent = node.parent
    rule = _ROLE_RULES.get(parent.type)
    found = rule(parent, node) if rule is not None else None
    return found if found is not None else _target_role(node)


def _target_role(node: Any) -> tuple[Role, VarKind | None]:
    """A name an assignment, `for`, `with`, `except` or `del` binds, through any nesting
    of patterns; any other name reads."""
    child = node
    while (parent := child.parent).type in _PATTERNS:
        child = parent
    t = parent.type
    if t in ("assignment", "augmented_assignment") and _is(parent, "left", child):
        return "decl", "assign"
    if t in ("for_statement", "for_in_clause") and _is(parent, "left", child):
        return "decl", "for"
    if t == "as_pattern_target":
        return "decl", "except" if parent.parent.parent.type == "except_clause" else "with"
    if t == "delete_statement":
        return "decl", "del"
    return "ref", None


def redirect(node: Any) -> str:
    """'global' or 'nonlocal' for a name such a statement lists, else ''."""
    t = node.parent.type
    return {"global_statement": "global", "nonlocal_statement": "nonlocal"}.get(t, "")


def is_call(node: Any, role: Role) -> bool:
    """Whether the token, or the attribute it ends, is the callee of a call."""
    callee = node.parent if role == "member" and node.parent.type == "attribute" else node
    return callee.parent.type == "call" and _is(callee.parent, "function", callee)


def root_name(node: Any, source: bytes) -> str:
    """The name a receiver expression starts from: its leftmost identifier, or the callee
    of a call in it (`C().x` -> `C`); '' for anything else."""
    while node is not None:
        if node.type == "identifier":
            return _text(node, source)
        field = {"attribute": "object", "call": "function", "subscript": "value"}.get(node.type)
        if field is None:
            return ""
        node = node.child_by_field_name(field)
    return ""


def receiver(node: Any, role: Role, source: bytes) -> tuple[str, str]:
    """(receiver as written, its root name) of a member or keyword argument token."""
    parent = node.parent
    if role == "member" and parent.type == "attribute":
        obj = parent.child_by_field_name("object")
        return _text(obj, source), root_name(obj, source)
    if role == "member":  # a dotted name in a pattern: `case pkg.Color.RED`
        prefix = source[parent.start_byte : node.start_byte].decode("utf-8", "replace")
        return prefix.rstrip("."), _text(parent.named_children[0], source)
    call = parent.parent.parent if parent.parent.type == "argument_list" else None
    if call is not None and call.type == "call":
        return _text(call.child_by_field_name("function"), source), ""
    return "", ""


def import_spec(node: Any, source: bytes) -> str:
    """For `X` in `from m import X as Y`: the module `m`; '' for a module path token."""
    aliased = node.parent.parent
    if aliased.type != "aliased_import" or aliased.parent.type != "import_from_statement":
        return ""
    return _text(aliased.parent.child_by_field_name("module_name"), source)


# ---------------------------------------------------------------------------- bindings


def binding(node: Any, kind: VarKind, source: bytes) -> tuple[str, str, str, bool, str]:
    """(module_spec, imported, value_type, dynamic_module, fixture_name) of a binding."""
    if kind in ("import", "import_alias", "from_import"):
        return (*_import_names(node, kind, source), "", False, "")
    if kind == "assign" and node.parent.type == "assignment" and _is(node.parent, "left", node):
        right = node.parent.child_by_field_name("right")
        value_type = _annotation(node.parent.child_by_field_name("type"), source)
        dynamic = _callee(right, source) in _DYNAMIC_IMPORTS
        return "", "", value_type or _value_type(right, source), dynamic, ""
    if kind == "param" and node.parent.type in ("typed_parameter", "typed_default_parameter"):
        return "", "", _annotation(node.parent.child_by_field_name("type"), source), False, ""
    if kind == "def":
        return "", "", "", False, _fixture_name(node.parent, source)
    return "", "", "", False, ""


def _import_names(node: Any, kind: VarKind, source: bytes) -> tuple[str, str]:
    """(module_spec, imported) as `facts.Variable` holds them."""
    if kind == "import":
        return _text(node.parent, source), ""
    if kind == "from_import":
        stmt = node.parent.parent
        return _text(stmt.child_by_field_name("module_name"), source), _text(node, source)
    aliased = node.parent
    name = _text(aliased.child_by_field_name("name"), source)
    if aliased.parent.type == "import_from_statement":
        return _text(aliased.parent.child_by_field_name("module_name"), source), name
    return name, ""


def _callee(node: Any, source: bytes) -> str:
    if node is None or node.type != "call":
        return ""
    return _text(node.child_by_field_name("function"), source)


def _value_type(right: Any, source: bytes) -> str:
    if right is None:
        return ""
    if right.type == "call":
        fn = right.child_by_field_name("function")
        return _text(fn, source) if fn.type in ("identifier", "attribute") else ""
    return _LITERAL_TYPES.get(right.type, "")


def _annotation(node: Any, source: bytes) -> str:
    """The class an annotation names: `C`, `"C"`, `Optional[C]` or `C | None`."""
    if node is None:
        return ""
    if node.type == "type":
        return _annotation(node.named_children[0] if node.named_children else None, source)
    if node.type in ("identifier", "attribute"):
        return _text(node, source)
    if node.type == "string":
        content = _string_content(node, source)
        return content if re.fullmatch(r"[A-Za-z_][\w.]*", content) else ""
    if node.type == "binary_operator":
        left, right = node.child_by_field_name("left"), node.child_by_field_name("right")
        if right is not None and right.type == "none":
            return _annotation(left, source)
        return _annotation(right, source) if left is not None and left.type == "none" else ""
    head, arg = _generic_parts(node)
    if head is not None and _text(head, source).rsplit(".", 1)[-1] == "Optional":
        return _annotation(arg, source)
    return ""


def _generic_parts(node: Any) -> tuple[Any, Any]:
    """(head, first argument) of `Optional[C]` as a generic type or a subscript."""
    if node.type == "generic_type" and node.named_child_count == 2:
        params = node.named_children[1].named_children
        return node.named_children[0], params[0] if params else None
    if node.type == "subscript":
        return node.child_by_field_name("value"), node.child_by_field_name("subscript")
    return None, None


def _fixture_name(fn: Any, source: bytes) -> str:
    """The `name=` a pytest fixture decorator gives the function's requests, else ''."""
    for d in _decorators(fn):
        call = d.named_children[0] if d.named_children else None
        if call is None or call.type != "call" or not _callee(call, source).endswith("fixture"):
            continue
        for arg in call.child_by_field_name("arguments").named_children:
            value = arg.child_by_field_name("value")
            if arg.type == "keyword_argument" and value is not None and value.type == "string":
                if _text(arg.child_by_field_name("name"), source) == "name":
                    return _string_content(value, source)
    return ""


# ---------------------------------------------------------------------------- literals


def _string_content(string: Any, source: bytes) -> str:
    """The text between a string's quotes, interpolations included as written."""
    start, end = string.children[0], string.children[-1]
    return source[start.end_byte : end.start_byte].decode("utf-8", "replace")


def literal(node: Any, name: str, source: bytes) -> tuple[Role, str, str]:
    """(role, call_name, spec) of a match that is no identifier token: inside a string,
    a comment, or other text. `spec` is the module path before `.<name>` for a dotted
    string, and the whole content for an annotation string."""
    if node.type == "comment":
        return "comment", "", ""
    string = node
    while string is not None and string.type in _STRING_PARTS and string.type != "string":
        string = string.parent
    if string is None or string.type != "string":
        return "text", "", ""
    content, call_name = _string_content(string, source), _lookup_callee(string, source)
    if _all_entry(string, source):
        return "all_entry", call_name, ""
    if call_name.endswith("usefixtures"):
        return "fixture_mark", call_name, ""
    if _annotation_string(string) or call_name.rsplit(".", 1)[-1] in _FORWARD_REFS:
        return "string_annotation", call_name, content
    if content == name:
        return "string_exact", call_name, ""
    if content.endswith("." + name) and re.fullmatch(r"[\w.]+", content):
        return "string_dotted", call_name, content[: -len(name) - 1]
    return "string", call_name, ""


def _lookup_callee(string: Any, source: bytes) -> str:
    """The callee of the closest call the string is an argument of, or the subscripted
    expression when the string is a subscript key (`globals()["X"]` -> `globals`)."""
    parent = string.parent
    if parent.type == "subscript" and _is(parent, "subscript", string):
        value = parent.child_by_field_name("value")
        return _callee(value, source) or _text(value, source)
    node = string
    while (node := node.parent) is not None and node.type not in SCOPE_KINDS:
        if node.type == "call":
            return _callee(node, source)
        if node.type == "block":
            break
    return ""


def _all_entry(string: Any, source: bytes) -> bool:
    """An element of a module-level `__all__ = [...]`, `(...)` or `+= [...]`."""
    seq = string.parent
    stmt = seq.parent
    if seq.type not in ("list", "tuple") or stmt.type not in ("assignment", "augmented_assignment"):
        return False
    left = stmt.child_by_field_name("left")
    target = left is not None and _text(left, source) == "__all__"
    return target and _is(stmt, "right", seq) and enclosing(stmt) is None


def _annotation_string(string: Any) -> bool:
    node = string
    while (node := node.parent) is not None and node.type not in SCOPE_KINDS:
        if node.type == "type":
            return True
        if node.type == "block":
            break
    return False


def star_specs(root: Any, source: bytes) -> tuple[str, ...]:
    """The modules of the module-level `from m import *` statements, as written."""
    if not _STAR.search(source):
        return ()
    out: list[str] = []
    todo = list(reversed(root.named_children))
    while todo:
        node = todo.pop()
        if node.type == "import_from_statement" and any(
            c.type == "wildcard_import" for c in node.named_children
        ):
            out.append(_text(node.child_by_field_name("module_name"), source))
        elif node.type in _COMPOUND:
            todo.extend(reversed(node.named_children))
    return tuple(out)


# ---------------------------------------------------------------------------- resolve


def resolve(
    name: str,
    chain: Sequence[Scope],
    find: Callable[[int, str, int], int],
    redirected: Callable[[int, str], str],
    at: int,
) -> int:
    """The variable `name` read at byte `at` resolves to, -1 when free (a builtin, an
    injected or an undefined name). `chain` runs from the lookup scope to the module;
    `find(scope, name, before)` is the variable bound in `scope`, with a binding before
    byte `before` unless it is -1. Class scopes are invisible to the scopes nested in
    them; a read directly in a class or module body sees only earlier bindings
    (LOAD_NAME), and one from a nested scope sees any (LOAD_GLOBAL, closures)."""
    for i, s in enumerate(chain):
        if s.kind == "class" and i:
            continue
        how = redirected(s.id, name)
        if how == "global":
            return find(0, name, -1)
        if how == "nonlocal":
            continue
        var = find(s.id, name, at if i == 0 and s.kind in ("class", "module") else -1)
        if var >= 0:
            return var
    return -1

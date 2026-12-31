"""File-local evidence for TypeScript and JavaScript calls.

A bare callback has a lexical binding. A built-in method has a receiver. In
either case an unrelated declaration can be unique in the repository. Check
the syntax of each recorded site before retaining such an edge or a miss that
would ask for that name again when a new definition appears. A computed
method can have a local symbol key that no name lookup would find.
"""

from __future__ import annotations

from collections.abc import Iterator
from typing import TYPE_CHECKING, Any

from server.code.domain.extract.treesitter import ParsedFile, Symbol, node_text

if TYPE_CHECKING:
    from server.code.domain.extract.edges_treesitter import CallMiss, Edge

_FUNCTIONS = {
    "arrow_function", "function_expression", "function", "function_declaration",
    "generator_function_declaration", "generator_function", "method_definition",
}
_PARAMS = {"required_parameter", "optional_parameter"}
_DECLARATIONS = {"function_declaration", "generator_function_declaration"}
_STATIC = {
    "Number": {"isInteger", "isSafeInteger", "isFinite", "isNaN", "parseInt", "parseFloat"},
    "Object": {
        "assign", "create", "defineProperties", "defineProperty", "entries", "freeze",
        "fromEntries", "getOwnPropertyDescriptor", "getOwnPropertyDescriptors",
        "getOwnPropertyNames", "getOwnPropertySymbols", "getPrototypeOf", "groupBy",
        "hasOwn", "is", "isExtensible", "isFrozen", "isSealed", "keys", "preventExtensions",
        "seal", "setPrototypeOf", "values",
    },
    "Array": {"from", "fromAsync", "isArray", "of"},
    "String": {"fromCharCode", "fromCodePoint", "raw"},
    "AbortSignal": {"abort", "any", "timeout"},
    "Buffer": {"isBuffer", "isEncoding", "byteLength", "concat", "compare", "from", "alloc"},
}
_STRING_METHODS = {
    "at", "charAt", "charCodeAt", "codePointAt", "concat", "endsWith", "includes", "indexOf",
    "lastIndexOf", "localeCompare", "match", "matchAll", "normalize", "padEnd", "padStart",
    "repeat", "replace", "replaceAll", "search", "slice", "split", "startsWith", "substring",
    "substr", "toLocaleLowerCase", "toLocaleUpperCase", "toLowerCase", "toUpperCase", "trim",
    "trimEnd", "trimStart",
}


def _bind(pattern: Any, declaration: Any, names: dict[str, Any], source: bytes) -> None:
    """Only the value side of a destructure, never the key or the default expression."""
    pending = [pattern]
    while pending:
        part = pending.pop()
        if part is None:
            continue
        if part.type in {"identifier", "shorthand_property_identifier_pattern"}:
            names[node_text(part, source)] = declaration
        elif part.type in {"array_pattern", "object_pattern", "rest_pattern"}:
            pending.extend(part.named_children)
        elif part.type == "pair_pattern":
            pending.append(part.child_by_field_name("value"))
        elif part.type in {"assignment_pattern", "object_assignment_pattern"}:
            pending.append(part.child_by_field_name("left"))


def _bindings(scope: Any, source: bytes) -> dict[str, Any]:
    names: dict[str, Any] = {}
    if scope.type in _FUNCTIONS:
        params = scope.child_by_field_name("parameters")
        if params is not None:
            for param in params.named_children:
                name = param.child_by_field_name("pattern") if param.type in _PARAMS else param
                _bind(name, param, names, source)
        else:
            param = scope.child_by_field_name("parameter")
            _bind(param, param, names, source)
    elif scope.type == "catch_clause":
        _bind(scope.child_by_field_name("parameter"), scope, names, source)
    elif scope.type == "for_in_statement":
        _bind(scope.child_by_field_name("left"), scope, names, source)
    else:
        for stmt in scope.named_children:
            if stmt.type in _DECLARATIONS:
                _bind(stmt.child_by_field_name("name"), stmt, names, source)
            elif stmt.type in {"lexical_declaration", "variable_declaration"}:
                for decl in stmt.named_children:
                    if decl.type == "variable_declarator":
                        _bind(decl.child_by_field_name("name"), decl, names, source)
    return names


class ScriptCalls:
    """One parse. Cache only scopes inspected by a call, with no shared node references."""

    def __init__(self, pf: ParsedFile) -> None:
        self._source = pf.source
        self._root = pf.tree.root_node if pf.tree is not None else None
        self._scopes: dict[Any, dict[str, Any]] = {}
        self._writes: dict[bytes, bool] = {}
        self._dynamic = pf.lang == "javascript" and b"with" in pf.source
        self._escaped = b"\\u" in pf.source
        self._may_hoist = b"var" in pf.source
        self._global: dict[str, bool] = {}

    def _binding(self, site: Any, *, local: bool = False) -> Any:
        name = node_text(site, self._source)
        node = site.parent
        for _ in range(48):
            if node is None or node.type in {"switch_body", "with_statement"}:
                return None
            if local and node.type == "program":
                return None
            if node.type in _FUNCTIONS or node.type in {
                "statement_block", "for_statement", "for_in_statement", "catch_clause", "program",
            }:
                if node not in self._scopes:
                    self._scopes[node] = _bindings(node, self._source)
                if name in self._scopes[node]:
                    return self._scopes[node][name]
                if node.type in _FUNCTIONS and (not local or self._may_hoist):
                    return None  # a nested var can shadow a captured name
            node = node.parent
        return None

    def _callback(self, site: Any) -> bool:
        decl = self._binding(site, local=True)
        if decl is None or decl.type in {"catch_clause", "for_in_statement"}:
            return False
        if decl.type in _DECLARATIONS:
            return bool(decl.parent.type == "statement_block") and not self._written(site)
        if decl.type != "variable_declarator":
            pattern = decl.child_by_field_name("pattern") if decl.type in _PARAMS else decl
            if pattern is None or pattern.type != "identifier":
                return False
            if decl.child_by_field_name("value") is not None:
                return False
            return not self._written(site)
        block = decl.parent.parent
        kind = decl.parent.child_by_field_name("kind")
        if block is None or block.type != "statement_block" or kind is None or kind.type != "const":
            return False
        value = decl.child_by_field_name("value")
        # A factory or destructure can alias an exported function.
        return value is not None and value.type in _FUNCTIONS

    def _occurrences(self, key: bytes) -> list[Any] | None:
        # Visit the syntax at each spelling, without another walk of the
        # entire tree. Stop guessing for a common or escaped name.
        if self._root is None or not key or self._escaped:
            return None
        offset = 0
        found: list[Any] = []
        for _ in range(128):
            start = self._source.find(key, offset)
            if start < 0:
                return found
            offset = start + len(key)
            node = self._root.named_descendant_for_byte_range(start, offset)
            if node is not None and node.start_byte == start and node.end_byte == offset:
                found.append(node)
        return None

    def _written(self, site: Any) -> bool:
        # A parameter assigned an imported function can call that export.
        key = self._source[site.start_byte:site.end_byte]
        if key not in self._writes:
            if len(self._writes) >= 32:
                return True  # bound full-file searches for distinct names
            nodes = self._occurrences(key)
            self._writes[key] = nodes is None or any(
                n.type == "shorthand_property_identifier_pattern"
                or n.type == "identifier" and n.parent.type in {
                    "assignment_expression", "augmented_assignment_expression", "update_expression",
                    "for_in_statement", "pair_pattern", "array_pattern", "assignment_pattern",
                }
                for n in nodes
            )
        return self._writes[key]

    def _ambient(self, name: str) -> bool:
        if name not in self._global:
            self._global[name] = self._unshadowed(name.encode())
        return self._global[name]

    def _unshadowed(self, key: bytes) -> bool:
        nodes = self._occurrences(key)
        if nodes is None:
            return False
        for n in nodes:
            if key == b"Symbol" and n.type == "string_fragment":
                # Assignment through globalThis['Symbol'] can replace the constructor.
                access = n.parent.parent
                if (
                    access.type == "subscript_expression"
                    and access.parent.type in {
                        "assignment_expression", "augmented_assignment_expression",
                    }
                    and access.parent.child_by_field_name("left") == access
                ):
                    return False
            if n.type == "property_identifier" and n.parent.type == "member_expression":
                # A write through an alias such as globalThis.Object also shadows Object.
                outer = n.parent.parent
                if outer.type == "member_expression":
                    outer = outer.parent
                if outer.type in {"assignment_expression", "augmented_assignment_expression"}:
                    return False
            if n.type not in {
                "identifier", "type_identifier", "shorthand_property_identifier_pattern",
            }:
                continue
            parent = n.parent
            if n.type == "type_identifier" and parent.type in {
                "generic_type", "type_annotation", "union_type", "array_type",
            }:
                continue
            if parent.type == "call_expression" and n == parent.child_by_field_name("function"):
                continue
            if parent.type != "member_expression" or n != parent.child_by_field_name("object"):
                return False
            if parent.parent.type in {"assignment_expression", "augmented_assignment_expression"}:
                return False
        return True

    def _annotation(self, node: Any) -> str:
        if node is None or node.end_byte - node.start_byte > 96:
            return ""
        text = node_text(node, self._source).removeprefix(":").strip()
        names = {t.strip() for t in text.split("|")} - {"null", "undefined"}
        if names == {"string"}:
            return "string"
        if names in ({"string[]"}, {"readonly string[]"}):
            return "array"
        for owner in ("Array", "ReadonlyArray", "ArrayLike"):
            if names == {owner + "<string>"} and self._ambient(owner):
                return "index" if owner == "ArrayLike" else "array"
        return ""

    def _type(self, node: Any, depth: int = 0) -> str:
        """Recognize strings and strings read from typed arrays. Leave other types unknown."""
        if node is None or depth > 6:
            return ""
        if node.type in {"string", "template_string"}:
            return "string"
        if node.type == "identifier":
            decl = self._binding(node)
            if decl is None or decl.type not in _PARAMS | {"variable_declarator"}:
                return ""
            field = "name" if decl.type == "variable_declarator" else "pattern"
            pattern = decl.child_by_field_name(field)
            if pattern is None or pattern.type != "identifier":
                return ""
            ann = decl.child_by_field_name("type")
            if ann is not None:
                return self._annotation(ann)
            if decl.type != "variable_declarator" or decl.start_byte >= node.start_byte:
                return ""
            kind = decl.parent.child_by_field_name("kind")
            if kind is None or kind.type != "const":
                return ""
            return self._type(decl.child_by_field_name("value"), depth + 1)
        if node.type == "subscript_expression":
            index = node.child_by_field_name("index")
            if index is None:
                return ""
            if index.type == "binary_expression":
                op = index.child_by_field_name("operator")
                if op is None or op.type not in {"-", "*", "/", "%", "**", "&", "|", "^"}:
                    return ""
            elif index.type != "number":
                return ""
            obj = self._type(node.child_by_field_name("object"), depth + 1)
            return "string" if obj in {"array", "index", "string"} else ""
        if node.type == "ternary_expression":
            left = self._type(node.child_by_field_name("consequence"), depth + 1)
            if left and left == self._type(node.child_by_field_name("alternative"), depth + 1):
                return left
        if node.type == "call_expression":
            fn = node.child_by_field_name("function")
            if fn is None or fn.type != "member_expression":
                return ""
            prop = fn.child_by_field_name("property")
            op = node_text(prop, self._source) if prop is not None else ""
            if op in {"slice", "join"}:
                obj = self._type(fn.child_by_field_name("object"), depth + 1)
                if op == "slice" and obj in {"array", "string"}:
                    return obj
                if op == "join" and obj == "array":
                    return "string"
        return ""

    def local_or_builtin(self, node: Any) -> bool:
        if self._root is None or self._root.has_error or node.type != "call_expression":
            return False
        if self._dynamic:
            scope = node.parent
            for _ in range(48):
                if scope is None:
                    break
                if scope.type == "with_statement":
                    return False
                scope = scope.parent
            else:
                return False
        fn = node.child_by_field_name("function")
        if fn is None:
            return False
        if fn.type == "identifier":
            return self._callback(fn)
        if fn.type != "member_expression":
            return False
        obj = fn.child_by_field_name("object")
        prop = fn.child_by_field_name("property")
        if obj is None or prop is None:
            return False
        method = node_text(prop, self._source)
        if obj.type in {"identifier", "member_expression"} and obj.end_byte - obj.start_byte < 40:
            name = node_text(obj, self._source)
            owner = name.removeprefix("globalThis.")
            if method in _STATIC.get(owner, ()):
                return self._ambient(owner) and (name == owner or self._ambient("globalThis"))
        return method in _STRING_METHODS and self._type(obj) == "string"

    def rejected(self, site: tuple[int, int]) -> bool:
        start, end = site
        if self._root is None or not 0 <= start < end <= self._root.end_byte:
            return False
        node = self._root.named_descendant_for_byte_range(start, end)
        return bool(
            node is not None
            and node.start_byte == start
            and node.end_byte == end
            and self.local_or_builtin(node)
        )

    def symbol_calls(self, pf: ParsedFile) -> list[Edge]:
        """A module const initialized by Symbol() gives a computed method its identity."""
        if (
            self._root is None or b"Symbol" not in self._source
            or b"this" not in self._source or b"[" not in self._source
            or not self._ambient("Symbol")
        ):
            return []
        from server.code.domain.anchor import unnumbered

        # Distinct methods can share a spelling and even a line. The index
        # numbers repeated ids. Neither occurrence can stand in for the other.
        symbols: dict[str, Symbol | None] = {}
        for symbol in pf.symbols:
            if symbol.kind in {"function", "class"} and symbol.has_body:
                key = unnumbered(symbol.qualified_name)
                symbols[key] = symbol if key not in symbols else None
        calls: list[Edge] = []
        # Each key takes a bounded spelling search. A large generated table
        # cannot turn a file's edge pass into a scan for every constant.
        for i, name in enumerate(_symbol_keys(self._root, self._source)):
            if i >= 64:
                break
            uses = self._occurrences(self._source[name.start_byte:name.end_byte])
            if uses:
                calls.extend(_key_calls(pf, name, uses, symbols))
        return calls


def _symbol_keys(root: Any, source: bytes) -> Iterator[Any]:
    for statement in root.named_children:
        if statement.type != "lexical_declaration":
            continue
        kind = statement.child_by_field_name("kind")
        if kind is None or kind.type != "const":
            continue
        for decl in statement.named_children:
            name, value = decl.child_by_field_name("name"), decl.child_by_field_name("value")
            if (
                name is None or name.type != "identifier"
                or value is None or value.type != "call_expression"
            ):
                continue
            fn = value.child_by_field_name("function")
            if fn is not None and fn.type == "identifier" and node_text(fn, source) == "Symbol":
                yield name


def _instance_method(
    node: Any, symbols: dict[str, Symbol | None], pf: ParsedFile,
) -> Symbol | None:
    from server.code.domain.extract.lang_python import module_scope
    from server.code.domain.extract.lang_typescript import _with_decorators
    from server.code.domain.extract.lang_typescript_nodes import _key_text

    if (
        node.type != "method_definition" or node.parent.type != "class_body"
        or any(c.type in {"static", "get", "set"} for c in node.children)
    ):
        return None
    cls = node.parent.parent
    outer = cls.parent
    if outer.type == "export_statement":
        outer = outer.parent
    if (
        cls.type not in {"class_declaration", "abstract_class_declaration"}
        or outer.type != "program"
    ):
        return None
    owner_name = _key_text(cls.child_by_field_name("name"), pf.source)
    owner = symbols.get(f"{module_scope(pf.path)}::{owner_name}")
    if owner is None or owner.kind != "class" or owner.name != owner_name:
        return None
    name = _key_text(node.child_by_field_name("name"), pf.source)
    method = symbols.get(f"{owner.qualified_name}::{name}")
    span = _with_decorators(node)
    if (
        method is None or method.kind != "function" or method.name != name
        or method.start_line != span.start_point[0] + 1 or method.end_line != span.end_point[0] + 1
        or not owner.start_line <= method.start_line <= method.end_line <= owner.end_line
    ):
        return None
    return method


def _key_calls(
    pf: ParsedFile, declaration: Any, uses: list[Any],
    symbols: dict[str, Symbol | None],
) -> list[Edge]:
    """Require one declaration, one method and only direct calls through this key."""
    from server.code.domain.extract.edges_treesitter import TYPED_RECEIVER_CONFIDENCE, Edge

    target = None
    calls = []
    for use in uses:
        if use == declaration or use.type == "string_fragment":
            continue
        prop = use.parent
        if prop.type == "computed_property_name" and prop.named_children == [use]:
            # The key is evaluated when the class is defined.
            if target is not None or use.start_byte < declaration.parent.end_byte:
                return []
            target = prop.parent
            continue
        call = prop.parent
        receiver = prop.child_by_field_name("object")
        # A parameter, local binding, write or escape can change the meaning
        # of the same spelling. Leave that key to the compiler.
        if (
            prop.type != "subscript_expression" or prop.child_by_field_name("index") != use
            or receiver is None or receiver.type != "this"
        ):
            return []
        # Taking a bound reference neither calls nor replaces the method.
        if call.type == "member_expression" and call.child_by_field_name("object") == prop:
            attr = call.child_by_field_name("property")
            if attr is not None and node_text(attr, pf.source) == "bind":
                continue
        if call.type != "call_expression" or call.child_by_field_name("function") != prop:
            return []
        calls.append(call)
    if target is None or (callee := _instance_method(target, symbols, pf)) is None:
        return []
    found = []
    for site in calls:
        node = site.parent
        # An arrow closes over this. A nested function has its own receiver.
        while node is not None and node.type not in {"class_body", "with_statement"}:
            if node.type in _FUNCTIONS and node.type != "arrow_function":
                break
            node = node.parent
        if node is None or node.parent != target.parent:
            continue
        caller = _instance_method(node, symbols, pf)
        body = node.child_by_field_name("body")
        if caller is None or body is None or site.start_byte < body.start_byte:
            continue
        found.append(Edge(
            "calls", caller.id, callee.id, caller.qualified_name, callee.qualified_name,
            pf.path, site.start_point[0] + 1, TYPED_RECEIVER_CONFIDENCE,
            ((site.start_byte, site.end_byte),),
        ))
    return found


def script_calls(
    pf: ParsedFile, edges: list[Edge], misses: list[CallMiss]
) -> tuple[list[Edge], list[CallMiss]]:
    """A line can group several calls. Keep the row and sites the syntax cannot disprove."""
    from dataclasses import replace

    from server.code.domain.extract.edges_treesitter import REPO_WIDE_CONFIDENCE, dedupe_edges

    if (
        pf.lang not in {"typescript", "javascript"}
        or pf.tree is None
        or pf.tree.root_node.has_error
    ):
        return edges, misses
    sites = ScriptCalls(pf)
    calls = []
    for edge in edges:
        if (
            edge.edge_kind != "calls"
            or edge.confidence != REPO_WIDE_CONFIDENCE
            or not edge.site_ranges
        ):
            calls.append(edge)
            continue
        left = tuple(r for r in edge.site_ranges if not sites.rejected(r))
        if left:
            calls.append(edge if left == edge.site_ranges else replace(edge, site_ranges=left))
    # Repair can bind a single miss without a parse. Preserve all ranges
    # of a mixed miss so it still requires a fresh parse.
    pending = [
        m for m in misses
        if not m.site_ranges or not all(sites.rejected(r) for r in m.site_ranges)
    ]
    keyed = sites.symbol_calls(pf)
    return dedupe_edges(calls + keyed) if keyed else calls, pending

"""The registration facts of a JavaScript, TypeScript or Python file (`registrations.py`
lists the keys): a function handed to an event emitter, a signal or an observer's method,
or put in a list, and the code that emits the event or calls what the list holds.

`receiver` holds the tokens that say which emitter or list it is: `type:Billing`, the
class of the object, and `module:src/bus#bus`, the module it comes from and its name
there. Two rows mean the same object only when they share a token. A local or a parameter
whose type the file does not state has none, nor has one that hides a name of an outer
function or a typed one of the top level, a name the file imports from two modules, or the
`this` of a function that is no method of the class around it.

A pattern over the bytes finds the sites and the tree is asked only there: one query over
every node costs more than all of this, and most files state nothing. The symbols, the
types, the imports and the bound names are read when a site first asks."""

from __future__ import annotations

import posixpath
import re
from collections import defaultdict
from collections.abc import Iterator
from functools import cache, cached_property
from typing import Any

from server.code.domain.extract.edges_treesitter import _fallback_caller
from server.code.domain.extract.lang_python import module_scope
from server.code.domain.extract.lang_typescript import _with_decorators
from server.code.domain.extract.lang_typescript_nodes import _is_function_like, _unwrap
from server.code.domain.extract.package_keys import py_import_bindings, ts_import_bindings
from server.code.domain.extract.py_receivers import PyReceiverTyper
from server.code.domain.extract.registrations import (
    CONDITIONAL_RECEIVER,
    MAX_KEY,
    OBSERVER_METHODS,
    Registration,
)
from server.code.domain.extract.spans import last_span_at
from server.code.domain.extract.treesitter import ParsedFile, node_text
from server.code.domain.extract.ts_receivers import _FUNCTION_NODES, ReceiverTyper

_ON = frozenset({"on", "once", "addListener", "prependListener", "addEventListener"})
_LIST_ADDS = frozenset({"push", "unshift", "append", "insert", "add"})
_SIGNAL_SENDS = frozenset({"send", "send_robust"})
# a library's types: two objects of one need not be the same
_LIBRARY_TYPES = frozenset({
    "EventEmitter", "EventTarget", "Subject", "BehaviorSubject", "Observable", "Signal",
    "Set", "Map", "Array", "list", "set", "dict",
})  # fmt: skip
# what binds names for the code in it, besides a class; the root of a Python tree is a
# "module" too
_PY_SCOPES = frozenset({"function_definition", "lambda"})
_NAMESPACES = frozenset({"internal_module", "module"})
_JS_SCOPES = _FUNCTION_NODES | _NAMESPACES
_CLASSES = frozenset({
    "class_declaration", "abstract_class_declaration", "class", "class_definition",
})  # fmt: skip
# what stands beside the base classes: a class has no method from any of them
_NO_BASES = frozenset({"implements_clause", "keyword_argument", "comment"})
# what gives a function without a name one, and in which field
_HOLDERS = {
    "variable_declarator": "name",
    "public_field_definition": "name",
    "field_definition": "property",
}
_SELF = frozenset({"this", "self", "cls"})
_CALLERS = ("function", "test")  # the kinds of the symbols that hold calls
_PY_VALUES = ("const", "type", "class")  # and of a Python module's other names
# not a setting: the characters of an emitter's text an event row keeps; another value needs a
# new FACTS_VERSION, or stored rows hold texts cut at two lengths
_MAX_CONTAINER = 80
_DOTTED = re.compile(r"[\w$#]+(?:\s*\??\.\s*[\w$#]+)*")
_WORD = re.compile(r"[\w$]+")
# what `_DOTTED` allows beside a dot, dropped from a name it matches whole
_AROUND_DOT = re.compile(r"[\s?]+")
_EXPORTS = re.compile(r"^(?:module\.)?exports\.")
_EXTENSION = re.compile(r"\.(?:d\.ts|[cm]?[jt]sx?|vue|svelte|astro|pyi?|ipynb)$")


def _sites(methods: frozenset[str]) -> re.Pattern[bytes]:
    """`.method(` and `@method(`, also with type arguments."""
    return re.compile(rf"[.@]\s*({'|'.join(sorted(methods))})(?=\s*[(<])".encode())


_JS_SITES = _sites(_ON | OBSERVER_METHODS | _LIST_ADDS | {"emit", "dispatchEvent", "forEach"})
_PY_SITES = _sites(
    _ON | OBSERVER_METHODS | _LIST_ADDS | _SIGNAL_SENDS | {"emit", "connect", "receiver"}
)
_JS_LOOPS = re.compile(
    rb"for\s*(?:await\s*)?\(\s*(?:const|let|var)\s+([\w$]+)\s+of\s+[\w$.#]+\s*\)"
)
_PY_LOOPS = re.compile(rb"for\s+(\w+)\s+in\s+[\w.]+\s*:")
# one import statement of Python, from the word on and to the end of its last line, so that
# no two matches share a line
_PY_IMPORT = re.compile(r"import[^\S\n]*(?:\([^()]*\))?[^\n]*")

_BLOCKS = frozenset({"block", "statement_block", "module", "program"})
_EXITS = re.compile(rb"\b(?:return|throw|raise)\b")
_JS_CALLED = "(call_expression function: (identifier) @called)"
_PY_CALLED = "(call function: (identifier) @called)"
# the names the functions of a tree bind: `@defined` where it can be a symbol of the file
_JS_BOUND = """
(function_declaration name: (_) @defined)
(generator_function_declaration name: (_) @defined)
(class_declaration name: (_) @defined)
(variable_declarator name: (identifier) @defined)
(shorthand_property_identifier_pattern) @bound
(pair_pattern value: (identifier) @bound)
(array_pattern (identifier) @bound)
(rest_pattern (identifier) @bound)
(assignment_pattern left: (identifier) @bound)
(arrow_function parameter: (identifier) @bound)
(catch_clause parameter: (identifier) @bound)
(for_in_statement left: (identifier) @bound)
"""
_PY_BOUND = """
(function_definition name: (_) @defined)
(class_definition name: (_) @defined)
(parameters (identifier) @bound)
(lambda_parameters (identifier) @bound)
(typed_parameter (identifier) @bound)
(default_parameter name: (identifier) @bound)
(typed_default_parameter name: (identifier) @bound)
(assignment left: (identifier) @bound)
(augmented_assignment left: (identifier) @bound)
(named_expression name: (identifier) @bound)
(for_statement left: (identifier) @bound)
(for_in_clause left: (identifier) @bound)
(as_pattern_target (identifier) @bound)
(as_pattern_target (tuple (identifier) @bound))
(pattern_list (identifier) @bound)
(tuple_pattern (identifier) @bound)
(list_pattern (identifier) @bound)
(list_splat_pattern (identifier) @bound)
(dictionary_splat_pattern (identifier) @bound)
(global_statement (identifier) @global)
(nonlocal_statement (identifier) @bound)
"""
_BOUND = {
    "javascript": _JS_BOUND + "(formal_parameters (identifier) @bound)",
    "typescript": _JS_BOUND
    + "(required_parameter pattern: (identifier) @bound)"
    + "(optional_parameter pattern: (identifier) @bound)",
    "python": _PY_BOUND,
}
# the names a class gives a value: a field, a constructor's parameter that is one, and what
# its code assigns to `this`
_JS_ASSIGNED = """
(assignment_expression
  left: (member_expression object: (this) property: (_) @name)
  right: (_))
"""
_FIELDS = {
    "javascript": _JS_ASSIGNED + "(field_definition property: (_) @name)",
    "typescript": _JS_ASSIGNED
    + "(public_field_definition name: (_) @name)"
    + '(_ [(accessibility_modifier) (override_modifier) "readonly"] pattern: (identifier) @name)',
}


@cache  # for the few grammars and the patterns above
def _query(language: Any, pattern: str) -> Any:
    import tree_sitter

    return tree_sitter.Query(language, pattern)


def _line(node: Any) -> int:
    return int(node.start_point[0]) + 1


def _end_line(node: Any) -> int:
    return int(node.end_point[0]) + 1


def _object(member: Any) -> Any:
    return _unwrap(member.child_by_field_name("object"))


def _arguments(call: Any) -> list[Any]:
    """The positional arguments."""
    listed = call.child_by_field_name("arguments")
    if listed.type not in ("arguments", "argument_list"):
        return []  # a generator
    return [a for a in listed.named_children if a.type not in ("comment", "keyword_argument")]


def _parameters(function: Any) -> list[Any]:
    """The names of a function's parameters, without those it takes apart."""
    single = function.child_by_field_name("parameter")
    listed = function.child_by_field_name("parameters")
    nodes = [single] if single is not None else listed.named_children if listed is not None else []
    names = []
    for node in nodes:
        found = (node.child_by_field_name(field) for field in ("pattern", "left", "name"))
        named = next(filter(None, found), node)
        if named.type == "typed_parameter":  # `x: T` of Python has its name in no field
            named = next(iter(named.named_children), named)
        if named.type == "identifier":
            names.append(named)
    return names


def _token(kind: str, name: str) -> str:
    """'' for a name over the length of a key: a cut one could be another's."""
    return f"{kind}:{name}" if len(name) <= MAX_KEY else ""


def _conditional_child(parent: Any, child: Any) -> bool:
    """Whether reaching the parent still leaves a choice of running this child."""
    kind = parent.type
    if kind in ("if_statement", "ternary_expression"):
        return bool(child != parent.child_by_field_name("condition"))
    if kind == "conditional_expression":  # Python: consequence, condition, alternative
        parts = [p for p in parent.named_children if p.type != "comment"]
        return len(parts) != 3 or child != parts[1]
    if kind in ("boolean_operator", "binary_expression", "augmented_assignment_expression"):
        operator = parent.child_by_field_name("operator")
        return child == parent.child_by_field_name("right") and (
            kind == "boolean_operator"
            or operator is not None
            and operator.type in ("&&", "||", "??", "&&=", "||=", "??=")
        )
    if kind in ("while_statement", "for_statement", "for_in_statement"):
        return child in (
            parent.child_by_field_name("body"),
            parent.child_by_field_name("increment"),
        )
    if kind == "try_statement":
        return child.type in ("catch_clause", "except_clause", "else_clause")
    return kind in ("switch_case", "switch_default", "case_clause")


def _catches_all(statement: Any) -> bool:
    """A typed Python handler might let the exception through."""
    return statement.child_by_field_name("handler") is not None or any(
        child.type == "except_clause" and child.child_by_field_name("value") is None
        for child in statement.named_children
    )


def _optional_member(member: Any) -> bool:
    """An optional access before the registration can skip it, one on its result cannot."""
    while member.type == "member_expression":
        if any(c.type in ("optional_chain", "?.") for c in member.children):
            return True
        member = _object(member)
    return False


def event_facts(pf: ParsedFile, path: str) -> Iterator[Registration]:
    return _File(pf, path).facts()


class _File:
    def __init__(self, pf: ParsedFile, path: str) -> None:
        self._pf, self._source, self._path = pf, pf.source, path
        self._root = pf.tree.root_node
        self._python = pf.lang == "python"
        self._scopes = _PY_SCOPES if self._python else _JS_SCOPES
        self._outer: dict[int, Any] = {}  # a node's id -> the first that `_around` gives
        # a scope node's id -> the names it binds, each with the qualified name of the
        # symbol it is there, '' for any other value and None for a `global` of Python
        self._bound: defaultdict[int, dict[str, str | None]] = defaultdict(dict)
        self._guarded: dict[int, bool] = {}
        self._fields: dict[int, dict[str, bool]] = {}  # a class node's id -> `_read_fields`

    def _captures(self, pattern: str, node: Any) -> dict[str, list[Any]]:
        import tree_sitter

        cursor = tree_sitter.QueryCursor(_query(self._pf.tree.language, pattern))
        return defaultdict(list, cursor.captures(node))

    def _text(self, node: Any) -> str:
        return node_text(node, self._source)

    def _dotted(self, node: Any) -> str:
        """`bus`, `this.bus`, `app.signals.saved`; '' for any other expression."""
        if node.end_byte - node.start_byte > MAX_KEY:
            return ""  # a literal or a chain of calls: its text is not read
        written = self._text(node)
        return _AROUND_DOT.sub("", written) if _DOTTED.fullmatch(written) else ""

    def _around(self, node: Any) -> Iterator[Any]:
        """The scopes and the classes around `node`, innermost first."""
        while (node := self._outer_of(node)) is not None:
            yield node

    def _outer_of(self, node: Any) -> Any:
        # Each node on the way is remembered: `parent` walks down from the root, and a chain
        # of calls is as deep as it is long
        passed = []
        while node.id not in self._outer:
            passed.append(node.id)
            parent = node.parent
            if parent is None or parent.type in self._scopes or parent.type in _CLASSES:
                self._outer[node.id] = parent
            else:
                node = parent
        outer = self._outer[node.id]
        self._outer.update(dict.fromkeys(passed, outer))
        return outer

    # -- the sites ---------------------------------------------------------------------

    def facts(self) -> Iterator[Registration]:
        node_at = self._root.descendant_for_byte_range
        for site in (_PY_SITES if self._python else _JS_SITES).finditer(self._source):
            named = node_at(*site.span(1))
            if not named.type.endswith("identifier"):
                continue  # in a string or a comment
            member = named.parent
            call = member if member.type == "call" else member.parent  # `@receiver(...)`
            if call is None or call.type not in ("call", "call_expression"):
                continue
            if self._python and call.parent.type == "decorator":
                yield from self._decorator(call, self._text(named))
            elif member.type in ("member_expression", "attribute"):
                yield from self._call(named, call)
        for loop in (_PY_LOOPS if self._python else _JS_LOOPS).finditer(self._source):
            element = node_at(*loop.span(1))
            if element.type != "identifier":
                continue  # in a string or a comment
            loop_node = element.parent
            if loop_node.type in ("for_statement", "for_in_statement"):
                held, body = map(loop_node.child_by_field_name, ("right", "body"))
                yield from self._list_calls(held, element, body)

    def _call(self, named: Any, call: Any) -> Iterator[Registration]:
        method, line = self._text(named), _line(named)
        receiver, arguments = _object(named.parent), _arguments(call)
        if method in _SIGNAL_SENDS:
            signal = self._signal(receiver)
            # an object that no module names is a socket or a client
            if signal and self._origin(receiver, self._dotted(receiver)):
                yield self._event("emit", signal, line, self._caller(line), receiver)
            return
        if method == "connect" and not arguments:
            arguments = self._keyword(call, "receiver")
        if not arguments:
            return
        first = arguments[0]
        if method == "dispatchEvent":
            key = self._dispatch_name(first)
            yield self._event("dispatch", key, line, self._dispatch_scope(named), receiver)
        elif method in _ON and len(arguments) > 1:
            key = self._literal(first)
            target = not self._python and method == "addEventListener"
            if not key and not target:
                return
            handler = self._function(arguments[1])
            # A local closure without a symbol has a registration site but no link.
            if (
                handler
                or target
                and _unwrap(arguments[1]).type
                in ("identifier", "arrow_function", "function_expression")
            ):
                yield self._event(
                    "listen" if target else "on",
                    key,
                    line,
                    handler,
                    receiver,
                    optional=_optional_member(named.parent),
                )
        elif method == "emit":
            if key := self._literal(first):
                yield self._event("emit", key, line, self._caller(line), receiver)
        elif method in OBSERVER_METHODS:
            if handler := self._function(first):
                yield self._event(
                    "on",
                    f"{method}()",
                    line,
                    handler,
                    receiver,
                    optional=_optional_member(named.parent),
                )
        elif method in _LIST_ADDS:
            # `insert` takes a position first
            optional = _optional_member(named.parent)
            for value in arguments if method in ("push", "unshift") else arguments[-1:]:
                yield from self._list_add(receiver, value, line, optional=optional)
        elif method == "forEach":
            if _is_function_like(first) and (parameters := _parameters(_unwrap(first))):
                yield from self._list_calls(receiver, parameters[0], _unwrap(first))
        elif method == "connect" and (signal := self._signal(receiver)):
            if handler := self._function(first):
                yield self._event("on", signal, line, handler, receiver)

    def _dispatch_scope(self, node: Any) -> str:
        """A nested closure or a second function on the line can have a different owner."""
        owner = self._outer_of(node)
        if owner is None:
            return self._path
        if owner.type not in _FUNCTION_NODES:
            return ""
        # Match the span and binding used by the symbol extractor. A named
        # expression has its own inner name, but its variable names the symbol.
        declared = owner.parent if owner.parent.type in _HOLDERS else owner
        named = declared.child_by_field_name(_HOLDERS.get(declared.type, "name"))
        if named is None:
            return ""
        if declared.type == "variable_declarator":
            siblings = declared.parent.named_children
            if sum(n.type == "variable_declarator" for n in siblings) == 1:
                declared = declared.parent
        if declared.parent.type == "export_statement":
            declared = declared.parent
        elif declared.parent.type == "class_body":
            declared = _with_decorators(declared)
        symbol = self._symbols.get((self._text(named), _line(declared)), "")
        return symbol if symbol in self._functions else ""

    def _dispatch_name(self, value: Any) -> str:
        """Only an inline construction with an unshadowed Event or CustomEvent."""
        node = _unwrap(value)
        if node.type != "new_expression" or not node.child_by_field_name("arguments"):
            return ""
        constructor = node.child_by_field_name("constructor")
        if constructor is None or constructor.type != "identifier":
            return ""
        name = self._text(constructor)
        if (
            name not in ("Event", "CustomEvent")
            or name in self._top
            or self._is_imported(name)
            or self._local(constructor, name) is not None
            or f"{module_scope(self._path)}::{name}" in self._functions
        ):
            return ""
        # A named expression binds its name only inside the expression.
        for scope in self._around(constructor):
            if scope.type in ("class", "function_expression", "function", "generator_function"):
                local = scope.child_by_field_name("name")
                if local is not None and self._text(local) == name:
                    return ""
        arguments = _arguments(node)
        return self._literal(arguments[0]) if arguments else ""

    def _keyword(self, call: Any, name: str) -> list[Any]:
        """The value of the keyword argument `name`."""
        return [
            a.child_by_field_name("value")
            for a in call.child_by_field_name("arguments").named_children
            if a.type == "keyword_argument" and self._text(a.child_by_field_name("name")) == name
        ]

    def _decorator(self, call: Any, method: str) -> Iterator[Registration]:
        """`@bus.on("k")` and `@receiver(signal)`, also with a list of signals."""
        definition = call.parent.parent.child_by_field_name("definition")
        arguments = _arguments(call)
        # a decorator that the parser could not tie to a definition has none
        if definition is None or definition.type != "function_definition" or not arguments:
            return
        first, line = arguments[0], _line(call)
        named = definition.child_by_field_name("name")
        handler = self._text(named)
        # one in a loop is no symbol of the file
        handler = self._symbols.get((handler, _line(named)), handler)
        if method == "receiver":
            for node in first.named_children if first.type in ("list", "tuple") else [first]:
                if node.type != "comment" and (signal := self._signal(node)):
                    yield self._event("on", signal, line, handler, node)
        elif method in _ON and (key := self._literal(first)):
            emitter = call.child_by_field_name("function").child_by_field_name("object")
            if emitter is not None:
                yield self._event("on", key, line, handler, emitter)

    def _event(
        self, role: str, key: str, line: int, symbol: str, emitter: Any, *, optional: bool = False
    ) -> Registration:
        # only the head is read: each call of a long chain has the whole text before it here
        start = emitter.start_byte
        head = self._source[start : min(emitter.end_byte, start + 8 * _MAX_CONTAINER)]
        written = " ".join(head.decode("utf-8", "ignore").split())[:_MAX_CONTAINER]
        receiver = self._tokens(emitter)
        if role in ("on", "listen") and (optional or self._conditional(emitter)):
            receiver = CONDITIONAL_RECEIVER + receiver
        return Registration(role, key, line, symbol, written, receiver)

    @cached_property
    def _first_exit(self) -> dict[int, int]:
        """Block id to the end of its first statement that can skip later siblings."""
        first: dict[int, int] = {}
        # One walk per shared ancestor and kind of exit. A handler can catch a
        # throw but never a return. A finally block runs before either escapes.
        seen: set[tuple[int, bool]] = set()
        node_at = self._root.descendant_for_byte_range
        for match in _EXITS.finditer(self._source):
            keyword = node_at(*match.span())
            if keyword.type not in ("return", "throw", "raise"):
                continue
            node = keyword.parent
            if node is None or node.type != f"{keyword.type}_statement":
                continue
            thrown = keyword.type != "return"
            while (node.id, thrown) not in seen:
                seen.add((node.id, thrown))
                parent = node.parent
                if parent is None or parent.type in self._scopes:
                    break
                if (
                    thrown
                    and parent.type == "try_statement"
                    and node == parent.child_by_field_name("body")
                    and _catches_all(parent)
                ):
                    break
                if parent.type in _BLOCKS:
                    first[parent.id] = min(first.get(parent.id, node.end_byte), node.end_byte)
                node = parent
        return first

    def _conditional(self, node: Any) -> bool:
        """A branch outside the function controls its creation, not the call inside it."""
        # Registrations in one block or call chain share the walk up the tree.
        passed = []
        while node.id not in self._guarded:
            passed.append(node.id)
            parent = node.parent
            if parent is None or parent.type in self._scopes:
                guarded = False
                break
            if _conditional_child(parent, node) or (
                parent.type in _BLOCKS
                and node.start_byte >= self._first_exit.get(parent.id, parent.end_byte)
            ):
                guarded = True
                break
            node = parent
        else:
            guarded = self._guarded[node.id]
        self._guarded.update(dict.fromkeys(passed, guarded))
        return guarded

    def _signal(self, node: Any) -> str:
        """The key of a signal, by its name in its own module; '' for what is none."""
        name = self._dotted(node)
        if not name or name in _SELF:
            return ""
        if self._is_module(name) and self._local(node, name.partition(".")[0]) is None:
            return ""  # `asyncpg.connect(dsn)`
        origin = self._origin(node, name)
        return f"signal:{origin[1] if origin else name.rpartition('.')[2]}"

    def _literal(self, node: Any) -> str:
        """The text of a string, '' for one that is computed or holds an escape."""
        if node.type not in ("string", "template_string"):
            return ""
        parts = [c for c in node.named_children if c.type not in ("string_start", "string_end")]
        if len(parts) != 1 or parts[0].type not in ("string_fragment", "string_content"):
            return ""
        return "" if parts[0].named_children else self._text(parts[0])

    # -- the lists ---------------------------------------------------------------------

    def _list(self, node: Any) -> tuple[str, str]:
        """The key and the token of a list: a field of the class, or a name of a module."""
        name = self._dotted(node)
        head, _, field = name.partition(".")
        if head in _SELF:
            owner = self._class_name(self._class_node(node, head))
            known = owner and field and "." not in field
            return (f"{owner}.{field}", _token("type", owner)) if known else ("", "")
        origin = self._origin(node, name)
        return (f"[]{origin[1]}", _token("module", "#".join(origin))) if origin else ("", "")

    def _list_add(
        self, held: Any, value: Any, line: int, *, optional: bool
    ) -> Iterator[Registration]:
        node, name = self._reference(value)
        key, token = self._list(held) if name else ("", "")
        if not key:
            return
        if optional or self._conditional(held):
            token = CONDITIONAL_RECEIVER + token
        if handler := self._function(value):
            yield Registration("list_add", key, line, handler, receiver=token)
        elif node.type == "identifier" and (taker := self._taker(node, name)):
            # which function it is, the calls of this method say; so `symbol` stays empty
            if method := self._method(taker):
                yield Registration("list_add", f"{method}()", line, container=key, receiver=token)

    def _list_calls(self, held: Any, element: Any, body: Any) -> Iterator[Registration]:
        """The calls of a loop's element in its body."""
        name, written = self._text(element), self._text(body)
        if f"{name}(" not in written and f"{name}?.(" not in written:
            return  # most loops are over data
        key, token = self._list(held)
        if not key:
            return
        for called in self._captures(_PY_CALLED if self._python else _JS_CALLED, body)["called"]:
            if self._text(called) == name:
                line = _line(called)
                yield Registration("list_call", key, line, self._caller(line), receiver=token)

    # -- the functions -----------------------------------------------------------------

    @cached_property
    def _enclosing(self) -> Any:
        spans = [(s.start_line, s.end_line, s) for s in self._pf.symbols if s.kind in _CALLERS]
        return last_span_at(sorted(spans, key=lambda t: (t[0], -t[1])))

    @cached_property
    def _fallback(self) -> Any:
        return _fallback_caller(self._pf)

    def _caller(self, line: int) -> str:
        """The function that holds `line`, else its class, else the file: the names the
        `calls` edges give their callers."""
        return str((self._enclosing(line) or self._fallback(line)).qualified_name)

    @cached_property
    def _functions(self) -> set[str]:
        """The qualified names of the file's functions."""
        return {s.qualified_name for s in self._pf.symbols if s.kind in _CALLERS}

    @cached_property
    def _names(self) -> set[str]:
        """The qualified names of all symbols of the file."""
        return {s.qualified_name for s in self._pf.symbols}

    @cached_property
    def _symbols(self) -> dict[tuple[str, int], str]:
        """A name and first line identify a symbol only when unique in the file."""
        symbols: dict[tuple[str, int], str] = {}
        for symbol in self._pf.symbols:
            key = symbol.name, symbol.start_line
            symbols[key] = "" if key in symbols else symbol.qualified_name
        return symbols

    def _reference(self, value: Any) -> tuple[Any, str]:
        """The node and the text of the `f`, `this.h` or `Class.h` that `value` is, or that
        it calls `.bind(...)` on; no text for any other value."""
        node = _unwrap(value)
        if node.type == "call_expression" and (node := self._bind_target(node)) is None:
            return None, ""
        name = self._dotted(node)
        return node, name if name.count(".") < 2 else ""

    def _bind_target(self, node: Any) -> Any:
        """What `node` calls `.bind(...)` on, or None."""
        member = node.child_by_field_name("function")
        method = member.child_by_field_name("property")
        return _object(member) if method is not None and self._text(method) == "bind" else None

    def _function(self, value: Any) -> str:
        """The function `value` names: its qualified name when the file defines it, else its
        bare name; '' for a value the file does not say is one."""
        node, name = self._reference(value)
        if not name or name in _SELF:
            return ""
        head, _, member = name.partition(".")
        if head in _SELF:
            if (owner := self._class_node(node, head)) is None:
                return ""
            own = self._class_symbol(owner, node)
            elsewhere = self._can_hold(owner, own, member)
        else:
            local = self._local(node, head)
            own = f"{module_scope(self._path)}::{head}" if local is None else local
            elsewhere = local is None and self._is_imported(head)
            if elsewhere and not member and self._is_module(head):
                return ""
        if (qualified := f"{own}::{member}" if member else own) in self._functions:
            return qualified
        bare = member or (elsewhere and self._imported[name][1]) or name
        # an imported class is made and a constant is read, not called
        known = elsewhere and len(bare) <= MAX_KEY and not bare.lstrip("_")[:1].isupper()
        return bare if known else ""

    def _taker(self, node: Any, name: str) -> Any:
        """The function that `name` is a parameter of at `node`, or None."""
        binders = self._binders(node, name)
        names = [self._text(p) for p in _parameters(binders[0])] if binders else []
        # a first `self` or `cls` is the object of the method, which no caller hands over
        return binders[0] if name in (names[1:] if name in _SELF else names) else None

    def _method(self, function: Any) -> str:
        """The name `function` is called by, also one a field or a variable gives it."""
        named = function.child_by_field_name("name")
        if named is None and function.parent.type in _HOLDERS:
            named = function.parent.child_by_field_name(_HOLDERS[function.parent.type])
        return self._text(named) if named is not None else ""

    def _class_node(self, node: Any, name: str) -> Any:
        """The class whose object the `this`, `self` or `cls` that `name` is at `node`
        stands for, or None."""
        for a in self._around(node):
            if a.type in _CLASSES:
                return a
            method = a.type == "method_definition" and a.parent.type == "class_body"
            if name == "this" and a.type != "arrow_function" and not method:
                return None
        return None

    def _class_name(self, owner: Any) -> str:
        """The name other code has for a class: its variable's, else its own; '' for a class
        without one and for no class."""
        if owner is None:
            return ""
        held = owner.parent.type == "variable_declarator"
        named = (owner.parent if held else owner).child_by_field_name("name")
        return self._text(named) if named is not None else ""

    def _class_symbol(self, owner: Any, node: Any) -> str:
        """The qualified name of the class `owner` around `node`, '' when it is no symbol."""
        around = self._fallback(_line(node))
        # the name alone is not enough for a class without one inside `export default class`,
        # nor is the line for two classes in one
        same = around.name == (self._class_name(owner) or "default")
        return around.qualified_name if same and around.end_line == _end_line(owner) else ""

    def _can_hold(self, owner: Any, own: str, member: str) -> bool:
        """Whether `member`, when it is no method of the class `owner`, can be a function: by
        the value the class gives it, else as a method of a base class, which the file may
        not show."""
        if self._python:
            return f"{own}::{member}" not in self._names and self._extends(owner)
        if owner.id not in self._fields:
            self._fields[owner.id] = self._read_fields(owner)
        given = self._fields[owner.id].get(member)
        return self._extends(owner) if given is None else given

    def _read_fields(self, owner: Any) -> dict[str, bool]:
        """The names a class of a script gives a value -> whether each value is a function."""
        values: defaultdict[str, list[Any]] = defaultdict(list)
        for named in self._captures(_FIELDS[self._pf.lang], owner)["name"]:
            if self._class_node(named, "this") != owner:
                continue  # of a class or a function inside
            holder = named.parent
            if holder.type == "member_expression":
                value = _unwrap(holder.parent.child_by_field_name("right"))
                if value.type == "call_expression" and self._bind_target(value) is not None:
                    continue  # `this.h = this.h.bind(this)` says nothing of what `h` is
            else:
                value = holder.child_by_field_name("value")
            values[self._text(named)].append(value)
        # `h: Handler;` has no value: what the class assigns to `h` says what it is
        return {
            name: any(given) and all(v is None or _is_function_like(v) for v in given)
            for name, given in values.items()
        }

    def _extends(self, owner: Any) -> bool:
        """Whether the class has a base class."""
        bases = owner.child_by_field_name("superclasses") or next(
            (c for c in owner.named_children if c.type == "class_heritage"), None
        )
        return bases is not None and any(
            c.type not in _NO_BASES and self._text(c) != "object" for c in bases.named_children
        )

    # -- the receiver's tokens ---------------------------------------------------------

    @cached_property
    def _typer(self) -> ReceiverTyper | PyReceiverTyper:
        return PyReceiverTyper(self._pf) if self._python else ReceiverTyper(self._pf)

    def _tokens(self, node: Any) -> str:
        name = self._dotted(node)
        if not name:
            return ""
        origin, kind = self._origin(node, name), ""
        if name in _SELF:
            kind = self._class_name(self._class_node(node, name))
        elif origin is None or name in self._top:  # an import states no type
            kind = self._type(node, name)
        tokens = [_token("type", kind)] if kind and kind not in _LIBRARY_TYPES else []
        if origin:
            tokens.append(_token("module", "#".join(origin)))
        return " ".join(filter(None, tokens))

    def _type(self, node: Any, name: str) -> str:
        """The class of an object; '' for a name that hides another, since the typer records
        typed names only and would answer with the type of the hidden one."""
        head = name.partition(".")[0]
        if head in _SELF and self._class_node(node, head) is None:
            return ""  # the typer has the fields of the class in every function inside it
        # to the typer a name of a namespace is one of the file's top level
        binders = [a for a in self._binders(node, name) if a.type not in _NAMESPACES]
        several = len(binders) > 1
        own = binders and self._bound[binders[0].id][name] is not None  # not by a `global`
        if own and (several or self._typer.type_of(0, name)):  # 0: in no function
            return ""
        # after a `global` the typer would answer with the name of a function further out
        return self._typer.type_of(0 if several else _line(node), name)

    def _origin(self, node: Any, name: str) -> tuple[str, str] | None:
        """The module `name` comes from and its name there; None for a name that a function
        around `node` binds, or that the file imports from two modules."""
        head, _, last = name.rpartition(".")
        if self._is_imported(name):
            module, there = self._imported[name]
            origin = module, there or last
        elif head and self._is_imported(head):
            module, there = self._imported[head]
            if there and not self._python:
                return None  # a field of an imported object
            origin = module, last
            if there:  # `from app import signals` binds a module of the package
                origin = posixpath.normpath(posixpath.join(module, there)), last
        elif name in self._top:
            module = self._module_path(self._path)
            origin = module, _EXPORTS.sub("", name)  # as its importers name it
        else:
            return None
        return origin if module and self._local(node, name.partition(".")[0]) is None else None

    def _binders(self, node: Any, name: str) -> list[Any]:
        """The scopes around `node` that bind `name` or declare it `global`, innermost first,
        without the file."""
        around = [a for a in self._around(node) if a.type in self._scopes]
        if around and around[-1].id not in self._bound:
            self._read_bound(around[-1])
        return [a for a in around if name in self._bound[a.id]]

    def _local(self, node: Any, name: str) -> str | None:
        """The symbol that `name` is in the innermost scope around `node` that binds it, ''
        for any other value; None for a name of the file's top level."""
        binders = self._binders(node, name)
        return self._bound[binders[0].id][name] if binders else None

    def _read_bound(self, outermost: Any) -> None:
        """Fill `_bound` for the scope `outermost` and those inside it."""
        self._bound[outermost.id] = {}

        def bind(node: Any, name: str, symbol: str | None = "") -> None:
            # one of a class body stays there: it is no name for the code of the methods
            if (outer := self._outer_of(node)) is not None:
                self._bound[outer.id][name] = symbol

        found = self._captures(_BOUND[self._pf.lang], outermost)
        for n in found["bound"]:
            bind(n, self._text(n))
        for n in found["defined"]:  # last: `f = wrap(f)` after `def f` is still that function
            name = self._text(n)
            bind(n.parent, name, self._symbols.get((name, _line(n)), ""))
        for n in found["global"]:
            bind(n, self._text(n), None)

    def _statements(self) -> Iterator[Any]:
        """The statements of a script's top level; of an `export`, what it exports."""
        for node in self._root.named_children:
            yield node.child_by_field_name("declaration") or node

    @cached_property
    def _top(self) -> set[str]:
        """The variables and the classes of the file's top level."""
        if self._python:  # the parse lists them, also those in a top-level `if` or `try`
            return {
                s.name
                for s in self._pf.symbols
                if s.kind in _PY_VALUES and s.qualified_name.count("::") == 1
            }
        names: set[str] = set()
        for node in self._statements():
            if node.type in _CLASSES:
                named = [node.child_by_field_name("name")]
            elif node.type in ("lexical_declaration", "variable_declaration"):
                named = [child.child_by_field_name("name") for child in node.named_children]
            elif node.type == "expression_statement":  # `exports.hooks = []`
                assigned = (c for c in node.named_children if c.type == "assignment_expression")
                named = [child.child_by_field_name("left") for child in assigned]
            else:
                continue
            for n in filter(None, named):
                if n.type.endswith("_pattern"):  # `const { bus, hooks: [first] } = make()`
                    found = self._captures(_BOUND[self._pf.lang], n)["bound"]
                    names.update(map(self._text, found))
                else:
                    names.add(self._dotted(n))
        # the `this` of the top level is not the one of a class
        return {name for name in names if name and not name.startswith("this.")}

    def _is_imported(self, name: str) -> bool:
        return name.partition(".")[0] in self._import_words and name in self._imported

    @cached_property
    def _import_words(self) -> set[str]:
        """What `_imported` can bind: few files need the scan that says what it does."""
        return set(_WORD.findall(self._imports))

    @cached_property
    def _imports(self) -> str:
        """The text of the file's import statements; the scanner tries every character it
        is given."""
        if self._python:
            text = self._source.decode("utf-8", "replace")
            return "\n".join(
                text[text.rfind("\n", 0, m.start()) + 1 : m.end()]
                for m in _PY_IMPORT.finditer(text)
            )
        return "\n".join(
            self._text(node)
            for node in self._statements()
            if node.type == "import_statement"
            or (
                node.type in ("lexical_declaration", "variable_declaration")
                and b"require(" in self._source[node.start_byte : node.end_byte]
            )
        )

    @cached_property
    def _imported(self) -> dict[str, tuple[str, str | None]]:
        """A name an import binds -> its module, '' when the file imports it from two, and
        its name there: '' for what a `require` gives, None for a module or two names."""
        bound: dict[str, tuple[str, str | None]] = {}
        if self._python:
            found = py_import_bindings(self._imports, [])
            names: list[tuple[str, str, str | None]] = [
                *((local, spec, None) for spec, local in found.modules),
                *((local, spec, name) for spec, name, local, _ in found.froms),
            ]
            for local, spec, there in names:
                origin = self._module(spec), there
                known = bound.setdefault(local, origin)
                if known != origin:  # each in its own function, or one when the other fails
                    bound[local] = "", there if known[1] == there else None
            return bound
        for imp in ts_import_bindings(self._imports, []):
            module = self._module(imp.spec)
            for name, local, _ in imp.named:
                bound[local] = module, local if name == "default" else name
            if imp.default:  # it has no name there; most importers use the variable's
                bound[imp.default] = module, imp.default
            if imp.namespace:
                bound[imp.namespace] = module, "" if imp.required else None
        return bound

    def _is_module(self, name: str) -> bool:
        """Whether `name` is a module an import binds, which is neither a function nor a
        signal, or stands for two names, so that neither is known."""
        return self._is_imported(name) and self._imported[name][1] is None

    def _module(self, spec: str) -> str:
        """The module an import names: a file's path without its extension, or a package."""
        here = posixpath.dirname(self._path)
        if self._python:
            below = spec.lstrip(".")
            up, under = len(spec) - len(below), below.replace(".", "/")
            return (
                posixpath.normpath(posixpath.join(here, "../" * (up - 1), under)) if up else under
            )
        if spec.startswith("."):
            return self._module_path(posixpath.normpath(posixpath.join(here, spec)))
        return spec

    def _module_path(self, path: str) -> str:
        """The path an import names a file by: no extension, and a package by its
        directory."""
        stem = _EXTENSION.sub("", path)
        head, base = posixpath.split(stem)
        return head or "." if base == ("__init__" if self._python else "index") else stem
